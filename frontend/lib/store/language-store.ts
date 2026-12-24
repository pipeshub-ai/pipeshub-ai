'use client';

import { create } from 'zustand';
import { persist, createJSONStorage } from 'zustand/middleware';
import { SUPPORTED_LANGUAGES, type Language } from '@/lib/i18n/supported-languages';

export type { Language };

const APP_DEFAULT: Language = 'en-US';

interface LanguageState {
  language: Language;
  /**
   * True once the person picked a language themselves; false while the language follows the workspace default.
   * Absent in what older builds stored: then any language but the app's default counts as their own choice.
   */
  chosen?: boolean;
  setLanguage: (lang: Language) => void;
  /** Follows the workspace's default screen language ('' for none) unless the person chose their own. */
  applyWorkspaceDefault: (lang: string) => void;
}

function changeI18nLanguage(lang: Language) {
  if (typeof window !== 'undefined') {
    // Dynamic import to avoid SSR issues
    import('@/lib/i18n/config').then((module) => {
      module.default.changeLanguage(lang);
    });
  }
}

const isLanguage = (value: string): value is Language =>
  Object.prototype.hasOwnProperty.call(SUPPORTED_LANGUAGES, value);

export const useLanguageStore = create<LanguageState>()(
  persist(
    (set, get) => ({
      language: APP_DEFAULT,
      setLanguage: (lang) => {
        changeI18nLanguage(lang);
        set({ language: lang, chosen: true });
      },
      applyWorkspaceDefault: (lang) => {
        const { language, chosen } = get();
        if (chosen === true || (chosen === undefined && language !== APP_DEFAULT)) return;
        const target = isLanguage(lang) ? lang : APP_DEFAULT;
        if (target === language) return;
        changeI18nLanguage(target);
        set({ language: target, chosen: false });
      },
    }),
    {
      name: 'pipeshub-lang-state',
      storage: createJSONStorage(() => localStorage),
    }
  )
);
