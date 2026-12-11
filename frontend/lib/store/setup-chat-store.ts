'use client';

import { create } from 'zustand';
import { persist, createJSONStorage } from 'zustand/middleware';
import { accountOfToken } from '@/lib/auth/session-credential';
import { useAuthStore } from '@/config';
import type { SetupStepId } from '@/app/(main)/components/setup-list/setup-status';

/** A Settings form the setup chat has open over itself. The AI model forms are the model step card's own dialogs. */
export type SetupChatPanel = 'storage' | 'mail';

interface SetupChatState {
  /** Steps put off with "Not now", per organization: a browser can sign in to more than one. */
  skipped: Record<string, SetupStepId[]>;
  panel: SetupChatPanel | null;
  skip: (orgId: string, step: SetupStepId) => void;
  openPanel: (panel: SetupChatPanel | null) => void;
}

export const useSetupChatStore = create<SetupChatState>()(
  persist(
    (set) => ({
      skipped: {},
      panel: null,
      skip: (orgId, step) =>
        set((s) => {
          const list = s.skipped[orgId] ?? [];
          return list.includes(step) ? s : { skipped: { ...s.skipped, [orgId]: [...list, step] } };
        }),
      openPanel: (panel) => set({ panel }),
    }),
    {
      name: 'pipeshub-setup-chat',
      storage: createJSONStorage(() => localStorage),
      partialize: (s) => ({ skipped: s.skipped }),
    },
  ),
);

/** The signed-in organization's id, read from the access token; '' before there is one. */
export function useSetupChatOrgId(): string {
  return useAuthStore((s) => accountOfToken(s.accessToken)?.split(':')[1] ?? '');
}
