'use client';

import { Flex } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';
import { Notice } from '@/app/components/ui/notice';
import { asSentence } from '@/lib/api/error-description';
import type { Notice as GraphNotice, NoticeAction } from '../status';

const TONE = { info: 'neutral', warning: 'warning', error: 'danger' } as const;

function NoticeRow({ notice, onAction, alert }: { notice: GraphNotice; onAction?: (action: NoticeAction) => void; alert?: boolean }) {
  const { t } = useTranslation();
  return (
    <Notice
      tone={TONE[notice.level]}
      role={alert ? 'alert' : undefined}
      action={
        notice.action && onAction ? (
          <Button intent="accent" size="sm" onClick={() => onAction(notice.action!)}>
            {t(`graph.ui.action.${notice.action}`)}
          </Button>
        ) : null
      }
    >
      {t(notice.key)}
      {notice.detail ? ` ${asSentence(notice.detail)}` : null}
    </Notice>
  );
}

/**
 * Status of the graph and of the access check. The polite region is always in the page, so the first message is
 * announced; an error is its own alert, not nested inside it.
 */
export function Notices({ notices, onAction }: { notices: GraphNotice[]; onAction?: (action: NoticeAction) => void }) {
  return (
    <Flex direction="column" gap="2">
      <div role="status" aria-live="polite" style={{ display: 'flex', flexDirection: 'column', gap: 'var(--space-2)' }}>
        {notices
          .filter((n) => n.level !== 'error')
          .map((notice) => (
            <NoticeRow key={notice.key} notice={notice} onAction={onAction} />
          ))}
      </div>
      {notices
        .filter((n) => n.level === 'error')
        .map((notice) => (
          <NoticeRow key={notice.key} notice={notice} onAction={onAction} alert />
        ))}
    </Flex>
  );
}
