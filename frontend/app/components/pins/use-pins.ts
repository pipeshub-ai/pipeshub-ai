'use client';

import { useCallback, useEffect } from 'react';
import { useTranslation } from 'react-i18next';
import type { MenuAction } from '@/knowledge-base/components/item-action-menu';
import { toastApiFailure } from '@/lib/api/error-toast';
import { selectDashboardsEnabled, useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import type { PinnedItem } from './api';
import { usePinsStore } from './store';

export type Pinnable = Pick<PinnedItem, 'kind' | 'id' | 'title'> & Partial<PinnedItem>;

/** Pins come with the dashboards: while those are off, or not known to be on, nothing offers or shows one. */
export const usePinsEnabled = (): boolean => useFeatureFlagsStore(selectDashboardsEnabled);

/** Asks for the person's pins when a place that shows them opens. Null until they are known, and while pins are off. */
export function usePinnedItems(): { items: PinnedItem[] | null; incomplete: boolean; failed: boolean } {
  const enabled = usePinsEnabled();
  const load = usePinsStore((s) => s.load);
  const items = usePinsStore((s) => s.items);
  const incomplete = usePinsStore((s) => s.incomplete);
  const failed = usePinsStore((s) => s.failed);
  useEffect(() => {
    if (enabled) void load();
  }, [enabled, load]);
  return enabled ? { items, incomplete, failed } : { items: null, incomplete: false, failed: false };
}

/** Pins an item, or unpins it when it is pinned; a refusal shows the server's reason. */
export function useTogglePin(): (item: Pinnable) => Promise<void> {
  const { t } = useTranslation();
  const setPinned = usePinsStore((s) => s.setPinned);
  return useCallback(
    async (item) => {
      const pinned = !isPinned(usePinsStore.getState().items, item);
      try {
        await setPinned(item, pinned);
      } catch (error) {
        toastApiFailure(error, pinned ? t('pins.pinFailed') : t('pins.unpinFailed'));
      }
    },
    [setPinned, t],
  );
}

export const isPinned = (items: PinnedItem[] | null, item: Pick<PinnedItem, 'kind' | 'id'>): boolean =>
  items?.some((other) => other.kind === item.kind && other.id === item.id) ?? false;

/**
 * The entry of an item's "…" menu; false, which a menu leaves out, while pins are off. Until they are known it keeps its place and
 * can't be pressed: if it came into a menu that is open, the entries below would move, and a press would meet another than was meant.
 */
export function usePinAction(item: Pinnable): MenuAction | false {
  const { t } = useTranslation();
  const enabled = usePinsEnabled();
  const items = usePinsStore((s) => s.items);
  const toggle = useTogglePin();
  if (!enabled) return false;
  const pinned = isPinned(items, item);
  return { icon: pinned ? 'keep_off' : 'keep', label: pinned ? t('pins.unpin') : t('pins.pin'), disabled: items === null, onClick: () => void toggle(item) };
}
