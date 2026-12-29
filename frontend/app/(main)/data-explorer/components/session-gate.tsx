'use client';

import { useEffect, useState } from 'react';
import { Box, Flex, Heading, RadioCards, Select, Text } from '@radix-ui/themes';
import { IconButton } from '@/app/components/ui/icon-button';
import { Button } from '@/app/components/ui/button';
import { Card } from '@/app/components/ui/card';
import { IconTile } from '@/app/components/ui/icon-tile';
import { Badge } from '@/app/components/ui/badge';
import { Notice } from '@/app/components/ui/notice';
import Link from 'next/link';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import type { ExplorerStatus, SessionReason } from '../types';

const DURATIONS = [15, 30, 60, 120, 240, 480];

interface SessionGateProps {
  status: ExplorerStatus;
  starting: boolean;
  /** The last session ended (expired, or the server refused it): said above the form. */
  ended: 'expired' | 'refused' | 'ended' | null;
  failed: boolean;
  onStart: (reason: SessionReason, minutes: number) => void;
}

/**
 * Before any read: the admin says why they are looking. The reason and the session id go to the server's audit log;
 * the session is short and cannot be extended.
 */
export function SessionGate({ status, starting, ended, failed, onStart }: SessionGateProps) {
  const { t } = useTranslation();
  const [reason, setReason] = useState<SessionReason>('debugging');
  const durations = DURATIONS.filter((m) => m <= status.session.maxMinutes);
  const [minutes, setMinutes] = useState(() => {
    const wanted = Math.min(status.session.defaultMinutes, status.session.maxMinutes);
    return String(durations.includes(wanted) ? wanted : (durations[durations.length - 1] ?? 15));
  });

  return (
    <Flex align="center" justify="center" style={{ height: '100%', padding: 'var(--space-4)', overflowY: 'auto' }}>
      <Card padding="lg" className="enter" style={{ width: '100%', maxWidth: 560 }}>
        <Flex direction="column" gap="4">
          <Flex align="start" gap="3">
            <IconTile icon="account_tree" tone="accent" size="lg" />
            <Box style={{ flex: 1, minWidth: 0 }}>
              <Heading as="h1" size="5" weight="medium">{t('dataExplorer.title')}</Heading>
              <Text as="p" size="2" color="gray">{t('dataExplorer.session.subtitle')}</Text>
            </Box>
            {/* The page has no sidebar, so this is the way out. */}
            <IconButton size="md" asChild aria-label={t('common.close')}>
              <Link href="/chat/" aria-label={t('common.close')}>
                <MaterialIcon name="close" size={18} color="var(--text-secondary)" />
              </Link>
            </IconButton>
          </Flex>

          {ended ? (
            <Notice tone={ended === 'refused' ? 'danger' : 'warning'} icon="timer_off">
              {t(`dataExplorer.session.${ended}`)}
            </Notice>
          ) : null}

          <Flex direction="column" gap="2">
            <Text as="div" size="2" weight="medium" id="dx-reason-label">{t('dataExplorer.session.reasonLabel')}</Text>
            <RadioCards.Root
              aria-labelledby="dx-reason-label"
              value={reason}
              onValueChange={(v) => setReason(v as SessionReason)}
              columns={{ initial: '1', sm: '2' }}
              size="1"
            >
              {status.reasons.map((r) => (
                <RadioCards.Item key={r} value={r} style={{ minHeight: 44, alignItems: 'flex-start' }}>
                  <Flex direction="column" gap="1" width="100%">
                    <Text size="2" weight="medium">{t(`dataExplorer.reasons.${r}`)}</Text>
                    <Text size="1" color="gray">{t(`dataExplorer.reasons.${r}Hint`)}</Text>
                  </Flex>
                </RadioCards.Item>
              ))}
            </RadioCards.Root>
          </Flex>

          <Flex align="center" justify="between" gap="3" wrap="wrap">
            <Flex align="center" gap="2">
              <Text size="2" weight="medium" id="dx-length-label">{t('dataExplorer.session.lengthLabel')}</Text>
              <Select.Root value={minutes} onValueChange={setMinutes} size="2">
                <Select.Trigger aria-labelledby="dx-length-label" />
                <Select.Content>
                  {durations.map((m) => (
                    <Select.Item key={m} value={String(m)}>{t('dataExplorer.session.minutes', { n: m })}</Select.Item>
                  ))}
                </Select.Content>
              </Select.Root>
            </Flex>
            <Button icon="play_arrow" loading={starting} onClick={() => onStart(reason, Number(minutes))}>
              {t('dataExplorer.session.start')}
            </Button>
          </Flex>

          {failed ? (
            <Notice tone="danger" role="alert">
              {t('dataExplorer.session.startFailed')}
            </Notice>
          ) : null}

          <Flex gap="2" align="start" style={{ borderTop: '1px solid var(--gray-a4)', paddingTop: 'var(--space-3)' }}>
            <MaterialIcon name="shield_lock" size={16} color="var(--text-secondary)" style={{ marginTop: 2, flexShrink: 0 }} />
            <Text size="1" color="gray">{t('dataExplorer.session.notice')}</Text>
          </Flex>
        </Flex>
      </Card>
    </Flex>
  );
}

/** Minutes and seconds left; amber in the last five minutes. */
export function SessionTimer({ expiresAt, onExpire, onEnd }: { expiresAt: number; onExpire: () => void; onEnd: () => void }) {
  const { t } = useTranslation();
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  const left = Math.max(0, expiresAt - now);
  useEffect(() => {
    if (left === 0) onExpire();
  }, [left, onExpire]);
  const mm = Math.floor(left / 60000);
  const ss = Math.floor((left % 60000) / 1000).toString().padStart(2, '0');
  const soon = left < 5 * 60000;
  return (
    <Flex align="center" gap="2">
      <Badge size="md" icon="timer" tone={soon ? 'warning' : 'neutral'} className="figures" aria-live="off" title={t('dataExplorer.session.timerHint')}>
        {mm}:{ss}
      </Badge>
      <Button intent="secondary" size="sm" onClick={onEnd}>{t('dataExplorer.session.end')}</Button>
    </Flex>
  );
}
