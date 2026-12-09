'use client';

import { useCallback, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useToastStore } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { useDemoDataStore } from './store';

const UNDO_WINDOW_MS = 10_000;

/** Show or hide the demo for this person, with a toast when it cannot be saved. */
export function useDemoSwitch() {
  const { t } = useTranslation();
  const addToast = useToastStore((s) => s.addToast);
  const setIncludeInStore = useDemoDataStore((s) => s.setInclude);
  const setEnabledForEveryoneInStore = useDemoDataStore((s) => s.setEnabledForEveryone);
  const [busy, setBusy] = useState(false);

  const setInclude = useCallback(
    async (include: boolean | null): Promise<boolean> => {
      setBusy(true);
      try {
        await setIncludeInStore(include);
        return true;
      } catch (error) {
        toastApiFailure(error, t('demoData.switch.errorTitle'), t('demoData.switch.errorDescription'));
        return false;
      } finally {
        setBusy(false);
      }
    },
    [setIncludeInStore, t],
  );

  /**
   * Hide it from the chat landing. Nothing stays behind on the page, so the
   * toast says where to turn it back on, and Undo restores what was there.
   */
  const hideWithUndo = useCallback(async () => {
    const previous = useDemoDataStore.getState().status?.chosen ?? null;
    if (!(await setInclude(false))) return;
    addToast({
      variant: 'info',
      title: t('demoData.switch.hiddenTitle'),
      description: t('demoData.switch.hiddenDescription'),
      action: { label: t('demoData.switch.undo'), onClick: () => void setInclude(previous) },
      duration: UNDO_WINDOW_MS,
    });
  }, [addToast, setInclude, t]);

  /** Admins only. Turning it off also stops the sample accounts signing in. */
  const setEnabledForEveryone = useCallback(
    async (enabled: boolean): Promise<boolean> => {
      setBusy(true);
      try {
        await setEnabledForEveryoneInStore(enabled);
      } catch (error) {
        toastApiFailure(error, t('demoData.everyone.errorTitle'), t('demoData.switch.errorDescription'));
        return false;
      } finally {
        setBusy(false);
      }
      addToast(
        enabled
          ? { variant: 'success', title: t('demoData.everyone.onTitle'), duration: 4000 }
          : {
              variant: 'info',
              title: t('demoData.everyone.offTitle'),
              description: t('demoData.everyone.offDescription'),
              action: { label: t('demoData.switch.undo'), onClick: () => void setEnabledForEveryone(true) },
              duration: UNDO_WINDOW_MS,
            },
      );
      return true;
    },
    [addToast, setEnabledForEveryoneInStore, t],
  );

  return { setInclude, hideWithUndo, setEnabledForEveryone, busy };
}
