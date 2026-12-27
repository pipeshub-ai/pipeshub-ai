'use client';

import { create } from 'zustand';
import { persist, createJSONStorage } from 'zustand/middleware';
import { accountOfToken } from '@/lib/auth/session-credential';
import { useAuthStore } from '@/config';
import type { SetupStepId } from '@/app/(main)/components/setup-list/setup-status';

interface SetupChatState {
  /** Steps put off with "Not now", per organization: a browser can sign in to more than one. */
  skipped: Record<string, SetupStepId[]>;
  skip: (orgId: string, step: SetupStepId) => void;
}

export const useSetupChatStore = create<SetupChatState>()(
  persist(
    (set) => ({
      skipped: {},
      skip: (orgId, step) =>
        set((s) => {
          const list = s.skipped[orgId] ?? [];
          return list.includes(step) ? s : { skipped: { ...s.skipped, [orgId]: [...list, step] } };
        }),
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
