'use client';

import { useId, useRef } from 'react';
import Link from 'next/link';
import { Button, Flex, IconButton, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import type { PinnedItem } from './api';
import { pinnedHref, pinnedIcon } from './pinned-link';
import { usePinsStore } from './store';
import { usePinnedItems, useTogglePin } from './use-pins';

/**
 * Everything the person has pinned, above the lists of All artifacts. Not there until the first pin. `onEmptied`: the last one was
 * unpinned and the group is about to go, so the page takes the keyboard.
 */
export function PinnedGroup({ onEmptied }: { onEmptied?: () => void }) {
  const { t } = useTranslation();
  const headingId = useId();
  const listRef = useRef<HTMLUListElement>(null);
  const { items, incomplete, failed } = usePinnedItems();
  const load = usePinsStore((s) => s.load);
  const toggle = useTogglePin();
  const shown = items ?? [];
  if (shown.length === 0 && !incomplete && !failed) return null;

  const unpin = (item: PinnedItem) => {
    // The row goes with its button: the keyboard keeps its place in the list, or goes to the next row's button.
    const buttons = Array.from(listRef.current?.querySelectorAll<HTMLButtonElement>('button') ?? []);
    const at = shown.indexOf(item);
    const next = buttons[at + 1] ?? buttons[at - 1];
    if (next) next.focus();
    else onEmptied?.();
    void toggle(item);
  };

  return (
    <section aria-labelledby={headingId} style={{ flexShrink: 0, borderBottom: '1px solid var(--border-subtle)', padding: 'var(--space-2) var(--space-4)' }}>
      <h2 id={headingId} style={{ margin: 0, fontSize: 'var(--font-size-1)', lineHeight: 'var(--line-height-1)', fontWeight: 'var(--font-weight-medium)', color: 'var(--text-secondary)' }}>
        {t('pins.title')}
      </h2>
      {shown.length > 0 ? (
        <ul ref={listRef} style={{ listStyle: 'none', margin: 'var(--space-1) 0 0', padding: 0, maxHeight: '30vh', overflowY: 'auto' }}>
          {shown.map((item) => (
            <li key={`${item.kind}:${item.id}`}>
              <Flex align="center" gap="2">
                <Link
                  href={pinnedHref(item)}
                  className="touch-size"
                  style={{ flex: 1, minWidth: 0, boxSizing: 'border-box', paddingBlock: 6, display: 'flex', alignItems: 'center', gap: 'var(--space-2)', color: 'var(--text-primary)', textDecoration: 'none' }}
                >
                  <span aria-hidden style={{ display: 'inline-flex', flexShrink: 0 }}>{pinnedIcon(item)}</span>
                  <Text size="2" truncate dir="auto" title={item.title}>{item.title}</Text>
                  <Text size="1" style={{ flexShrink: 0, color: 'var(--text-secondary)' }}>{item.kind === 'dashboard' ? t('pins.dashboard') : t('pins.file')}</Text>
                </Link>
                <IconButton
                  type="button"
                  variant="ghost"
                  size="1"
                  color="gray"
                  className="touch-hit"
                  style={{ margin: 0 }}
                  aria-label={t('pins.unpinNamed', { name: item.title })}
                  title={t('pins.unpin')}
                  onClick={() => unpin(item)}
                >
                  <MaterialIcon name="keep_off" size={16} color="var(--text-secondary)" />
                </IconButton>
              </Flex>
            </li>
          ))}
        </ul>
      ) : null}
      {incomplete || failed ? (
        <Flex role="status" align="center" gap="3" mt="1" wrap="wrap">
          <Text size="1" style={{ color: 'var(--text-secondary)' }}>{failed ? t('pins.loadFailed') : t('pins.incomplete')}</Text>
          <Button size="1" variant="ghost" color="gray" className="touch-hit" onClick={() => void load()}>{t('action.tryAgain')}</Button>
        </Flex>
      ) : null}
    </section>
  );
}
