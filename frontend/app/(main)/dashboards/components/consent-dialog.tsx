'use client';

import { useLayoutEffect, useRef } from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { ConfirmationDialog } from '@/workspace/components';
import { formatNumber, formatWeekday } from '../format';
import type { DashboardDefinition, ReaderChange, ReadersAsked } from '../types';
import { Sentence } from './sentence';

/** Whether a change brings a tile that does not say what it counts. A text is there to read, and what goes needs no words. */
const isNotSaid = ({ tile, parts, text, sentence }: ReaderChange) => tile !== null && !parts.includes('removed') && !text && !sentence?.length;

/** What the people who read the dashboard will see of one change. */
function Change({ change, definition }: { change: ReaderChange; definition: DashboardDefinition }) {
  const { t } = useTranslation();
  const { tile, parts, title, text, sentence, timezone, weekStartsOn } = change;
  const removed = parts.includes('removed');
  const name = title ?? definition.tiles.find((one) => one.id === tile)?.title ?? (tile === null ? definition.title : t('dashboards.tile.untitled'));
  return (
    <li>
      <Text as="p" size="1" weight="medium" dir="auto" style={{ margin: 0, color: 'var(--text-primary)', overflowWrap: 'anywhere' }}>{name}</Text>
      {timezone ? (
        <Text as="p" size="1" style={{ margin: 0 }}>
          {timezone === 'viewer' ? t('dashboards.consent.viewerTimezone') : t('dashboards.page.timezone', { zone: timezone })}
        </Text>
      ) : null}
      {weekStartsOn ? <Text as="p" size="1" style={{ margin: 0 }}>{t('dashboards.consent.weekStart', { day: formatWeekday(weekStartsOn) })}</Text> : null}
      {removed ? <Text as="p" size="1" style={{ margin: 0 }}>{t('dashboards.consent.removed')}</Text> : null}
      {text ? <Text as="p" size="1" dir="auto" style={{ margin: 0, whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{text}</Text> : null}
      {sentence?.length ? <Sentence parts={sentence} /> : null}
      {isNotSaid(change) ? <Text as="p" size="1" style={{ margin: 0 }}>{t('dashboards.consent.notSaid')}</Text> : null}
    </li>
  );
}

export interface ConsentDialogProps {
  /** Null: nothing has to be asked. */
  asked: ReadersAsked | null;
  /** As it is now, for the names of the tiles that go. */
  definition: DashboardDefinition;
  saving: boolean;
  /** What asked for the save, and has the focus again after this. */
  returnTo: () => HTMLElement | null;
  onCancel: () => void;
  /** With the readers the yes is for. */
  onConfirm: (shareRevision: number) => void;
}

/**
 * Says who reads a dashboard, and every word that will be new to them, before it is saved. Nobody can agree to words that are not
 * there: while a tile does not say what it counts, the dialog can only be closed.
 */
export function ConsentDialog({ asked, definition, saving, returnTo, onCancel, onConfirm }: ConsentDialogProps) {
  const { t } = useTranslation();
  const asker = useRef(returnTo);
  const isAsked = asked !== null;
  useLayoutEffect(() => {
    asker.current = returnTo;
  });
  // The dialog returns to what has the focus when it opens. What was pressed lost it while it was off, or never had it: a click
  // gives a button none in Safari.
  useLayoutEffect(() => {
    if (isAsked) asker.current()?.focus();
  }, [isAsked]);
  if (!asked) return null;
  const notSaid = asked.changes.some(isNotSaid);
  return (
    <ConfirmationDialog
      open
      onOpenChange={(open) => {
        if (!open) onCancel();
      }}
      size="compact"
      confirmVariant="primary"
      title={t('dashboards.consent.title')}
      message={(
        <Flex direction="column" gap="2">
          <Text as="p" size="2" style={{ margin: 0 }}>{t('dashboards.list.readers', { value: formatNumber(asked.readers) })}</Text>
          <Text as="p" size="2" style={{ margin: 0 }}>{t('dashboards.consent.hint')}</Text>
          <Flex asChild direction="column" gap="2" style={{ maxHeight: 260, overflowY: 'auto', listStyle: 'none', margin: 0, padding: 0 }}>
            <ul tabIndex={0} aria-label={t('dashboards.consent.hint')}>
              {asked.changes.map((change) => <Change key={String(change.tile)} change={change} definition={definition} />)}
            </ul>
          </Flex>
          {notSaid ? <Text as="p" size="2" style={{ margin: 0 }}>{t('dashboards.tile.notDescribed')}</Text> : null}
        </Flex>
      )}
      confirmLabel={t('dashboards.consent.confirm')}
      confirmLoadingLabel={t('dashboards.consent.confirm')}
      hideConfirm={notSaid}
      isLoading={saving}
      returnFocus
      onConfirm={() => onConfirm(asked.shareRevision)}
    />
  );
}
