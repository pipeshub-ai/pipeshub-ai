'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import useSWR from 'swr';
import { useTranslation } from 'react-i18next';
import { SWR_POLICY } from '@/lib/api/swr-cache';
import { toastApiFailure } from '@/lib/api/error-toast';
import { selectIsAdmin, useUserStore } from '@/lib/store/user-store';
import { useSetupChatOrgId, useSetupChatStore } from '@/lib/store/setup-chat-store';
import { useSetupProgress, type SetupStepId } from '@/app/(main)/components/setup-list/setup-status';
import { getOnboardingStatus, updateOnboardingStatus } from '@/app/(main)/onboarding/api';
import { currentSetupStep, setupTranscript } from './transcript';

export const ONBOARDING_STATUS_KEY = 'onboarding/status';

const NONE: SetupStepId[] = [];

/**
 * The setup chat, for an admin of an organization whose onboarding is still `notConfigured`. Closing it marks the
 * onboarding skipped; reaching its last line marks it configured. A workspace already set up never shows it.
 */
export function useSetupChat(enabled: boolean) {
  const { t } = useTranslation();
  const isAdmin = useUserStore(selectIsAdmin) === true;
  const on = enabled && isAdmin;
  const status = useSWR(on ? ONBOARDING_STATUS_KEY : null, getOnboardingStatus, SWR_POLICY.sessionStable);
  const progress = useSetupProgress(on);
  const orgId = useSetupChatOrgId();
  const skipped = useSetupChatStore((s) => s.skipped[orgId] ?? NONE);
  const steps = progress.steps;
  const current = steps ? currentSetupStep(steps, skipped) : null;
  const notConfigured = status.data?.status === 'notConfigured';
  // Only a chat that was shown with a step open says its last line; one already finished on arrival stays away.
  const [shownOpen, setShownOpen] = useState(false);
  const [closed, setClosed] = useState(false);
  const finishing = useRef(false);
  const ended = steps !== null && current === null;

  useEffect(() => {
    if (on && notConfigured && current) setShownOpen(true);
  }, [on, notConfigured, current]);

  useEffect(() => {
    if (!on || !ended || !notConfigured || finishing.current) return;
    finishing.current = true;
    updateOnboardingStatus('configured')
      // Or a step that later reads not done brings the chat back, and closing it writes `skipped`.
      .then(() => status.mutate({ status: 'configured' }, { revalidate: false }))
      .catch(() => {
        // Tried again on the next visit, when every step reads done on arrival.
        finishing.current = false;
      });
  }, [on, ended, notConfigured, status.mutate]);

  const lines = useMemo(() => (steps ? setupTranscript(steps, skipped) : []), [steps, skipped]);

  const close = useCallback(async () => {
    setClosed(true);
    try {
      await updateOnboardingStatus('skipped');
      void status.mutate({ status: 'skipped' }, { revalidate: false });
    } catch (err) {
      setClosed(false);
      toastApiFailure(err, t('setupChat.closeFailed'));
    }
  }, [status, t]);

  const skip = useCallback((step: SetupStepId) => useSetupChatStore.getState().skip(orgId, step), [orgId]);

  const visible = on && !closed && steps !== null && (ended ? shownOpen : notConfigured);

  return {
    visible,
    steps,
    current,
    lines,
    mailDone: steps?.some((s) => s.id === 'mail' && s.done) ?? false,
    close,
    skip,
    refresh: progress.refresh,
  };
}

export type SetupChat = ReturnType<typeof useSetupChat>;
