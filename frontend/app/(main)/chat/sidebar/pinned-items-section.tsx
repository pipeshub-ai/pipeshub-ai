'use client';

import { useEffect, useId, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { CHAT_ITEM_HEIGHT } from '@/app/components/sidebar';
import { pinnedHref, pinnedIcon, usePinnedItems, usePinsEnabled } from '@/app/components/pins';
import { useIsBelowDesktop } from '@/lib/hooks/use-is-mobile';
import { useMobileSidebarStore } from '@/lib/store/mobile-sidebar-store';
import { ChatSectionHeader } from './chat-section-header';
import { readRailMemory, writeRailMemory } from './rail-memory';
import { SidebarItem } from './sidebar-item';

/** Rows of pinned items in the rail; the rest are behind See all. */
export const RAIL_PINNED_ITEMS = 5;

/**
 * The files and dashboards a person has pinned, a group of its own above the chats: a pinned chat stays among the chats. Absent
 * until the first pin. A failure shows nothing here; All artifacts says so.
 */
export function PinnedItemsSection() {
  const { t } = useTranslation();
  const headingId = useId();
  const enabled = usePinsEnabled();
  const { items, failed } = usePinnedItems();
  const closeMobileSidebar = useMobileSidebarStore((s) => s.close);
  const isMobile = useIsBelowDesktop();
  // The first load keeps the room the group took last time, so the chats under it do not move when it arrives.
  const [lastTime] = useState(() => readRailMemory('pinnedRows') ?? 0);
  const shown = (items ?? []).slice(0, RAIL_PINNED_ITEMS);
  const rows = shown.length + ((items?.length ?? 0) > RAIL_PINNED_ITEMS ? 1 : 0);
  useEffect(() => {
    if (items !== null) writeRailMemory('pinnedRows', rows);
  }, [items, rows]);

  if (!enabled) return null;
  const waiting = items === null && !failed && lastTime > 0;
  if (rows === 0 && !waiting) return null;
  const close = () => {
    if (isMobile) closeMobileSidebar();
  };
  return (
    // A group, not a landmark: All artifacts has one of the same name.
    <div role="group" aria-labelledby={headingId} style={{ marginBottom: 'var(--space-4)' }}>
      <div id={headingId}>
        <ChatSectionHeader size="rail" title={t('pins.title')} />
      </div>
      {waiting ? (
        <div data-pinned-room="" style={{ height: `calc(${lastTime} * ${CHAT_ITEM_HEIGHT})` }} />
      ) : (
        <>
          {shown.map((item) => (
            <SidebarItem key={`${item.kind}:${item.id}`} icon={<span aria-hidden>{pinnedIcon(item)}</span>} label={item.title} href={pinnedHref(item)} onClick={close} />
          ))}
          {rows > RAIL_PINNED_ITEMS ? <SidebarItem label={t('pins.seeAll')} href="/artifacts/" prefetch onClick={close} /> : null}
        </>
      )}
    </div>
  );
}
