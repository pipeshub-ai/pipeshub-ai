'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { Badge, Button, Dialog, Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { ShimmerBar, SrLabel } from '@/app/components/data-display/page-skeletons';
import { LoadingButton } from '@/app/components/ui/loading-button';
import { useFocusReturn } from '@/lib/hooks/use-focus-return';
import { toast } from '@/lib/store/toast-store';
import { formatDateTime } from '@/lib/utils/formatters';
import { DashboardsApi } from '../api';
import { formatNumber } from '../format';
import { accessEnded, readersAsked, reasonOf } from '../sharing-words';
import type { DashboardVersion, OwnDashboard, ReadersAsked } from '../types';
import { ConsentDialog } from './consent-dialog';

type Failure = 'load' | 'changed' | 'gone' | 'failed';

export interface VersionHistoryProps {
  dashboard: OwnDashboard;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Reads the dashboard again. */
  onReload: () => void;
}

/** The versions of a dashboard, the one of now first. Bringing one back makes a new version, so only its readers are a reason to ask. */
export function VersionHistory({ dashboard, open, onOpenChange, onReload }: VersionHistoryProps) {
  const { t } = useTranslation();
  const { id, version, shareRevision } = dashboard;
  const [versions, setVersions] = useState<DashboardVersion[] | null>(null);
  const [failure, setFailure] = useState<Failure | null>(null);
  const [restoring, setRestoring] = useState<number | null>(null);
  const [toConfirm, setToConfirm] = useState<(ReadersAsked & { old: number }) | null>(null);
  const turn = useRef(0);
  const focusReturn = useFocusReturn();
  const pressed = useRef<HTMLButtonElement>(null);

  const load = useCallback(async () => {
    const mine = ++turn.current;
    setVersions(null);
    try {
      const { items } = await DashboardsApi.versions(id);
      if (mine === turn.current) setVersions(items);
    } catch (error) {
      if (mine !== turn.current) return;
      if (accessEnded(error)) onReload();
      else setFailure('load');
    }
  }, [id, onReload]);

  useEffect(() => {
    if (!open) return;
    setFailure(null);
    void load();
    return () => {
      turn.current += 1;
    };
  }, [open, load]);

  const restore = async (old: number, confirmAudience?: number) => {
    if (restoring !== null) return;
    setRestoring(old);
    setFailure(null);
    try {
      await DashboardsApi.restore(id, { version, shareRevision, restore: old, confirmAudience });
      toast.success(t('dashboards.history.restored', { value: formatNumber(old) }));
      onReload();
    } catch (error) {
      const { statusCode } = (error ?? {}) as { statusCode?: number };
      const asked = readersAsked(error);
      setToConfirm(asked && { ...asked, old });
      if (accessEnded(error)) onReload();
      else if (statusCode !== 409) setFailure('failed');
      else if (!asked) setFailure(reasonOf(error) === 'version_changed' ? 'changed' : 'gone');
      setRestoring(null);
    }
  };

  const outdated = failure === 'changed' || (versions !== null && versions[0]?.version !== version);
  return (
    <>
      <Dialog.Root open={open} onOpenChange={(next) => restoring === null && onOpenChange(next)}>
        <Dialog.Content {...focusReturn} style={{ maxWidth: '32rem', width: '100%', padding: 'var(--space-5)' }}>
          <Dialog.Title size="4">{t('dashboards.history.title')}</Dialog.Title>
          <Dialog.Description size="2" style={{ color: 'var(--text-secondary)' }}>{t('dashboards.history.hint')}</Dialog.Description>
          {outdated || (failure && failure !== 'load') ? (
            <Flex role="alert" direction="column" align="start" gap="2" mt="3">
              <Text size="2">{outdated ? t('dashboards.history.changedMeanwhile') : t(`dashboards.history.${failure as 'gone' | 'failed'}`)}</Text>
              {outdated ? <Button variant="soft" color="gray" size="1" className="touch-size" onClick={onReload}>{t('dashboards.edit.load')}</Button> : null}
            </Flex>
          ) : null}
          {failure === 'load' ? (
            <Flex role="alert" direction="column" align="start" gap="2" mt="3">
              <Text size="2">{t('dashboards.history.loadFailed')}</Text>
              <Button
                variant="soft" color="gray" size="1" className="touch-size"
                onClick={() => {
                  setFailure(null);
                  void load();
                }}
              >
                {t('action.tryAgain')}
              </Button>
            </Flex>
          ) : null}
          {versions === null && failure !== 'load' ? (
            <Flex direction="column" gap="2" mt="3">
              <SrLabel />
              {[0, 1, 2].map((n) => <ShimmerBar key={n} height={44} width="100%" />)}
            </Flex>
          ) : null}
          {versions ? (
            <ul aria-label={t('dashboards.history.title')} style={{ listStyle: 'none', margin: 'var(--space-3) 0 0', padding: 0 }}>
              {versions.map((one, place) => (
                <li key={one.version} style={{ borderTop: place ? '1px solid var(--border-subtle)' : undefined, padding: 'var(--space-2) 0' }}>
                  <Flex align="center" justify="between" gap="3">
                    <Flex direction="column" minWidth="0">
                      <Text size="2" dir="auto" style={{ overflowWrap: 'anywhere' }}>{one.title}</Text>
                      <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                        {t('dashboards.history.version', { value: formatNumber(one.version), when: formatDateTime(one.savedAt) })}
                      </Text>
                    </Flex>
                    {place === 0 ? <Badge color="gray" style={{ flexShrink: 0 }}>{t('dashboards.history.now')}</Badge> : (
                      <LoadingButton
                        variant="soft" color="gray" size="1" className="touch-size"
                        loading={restoring === one.version}
                        disabled={outdated || restoring !== null}
                        aria-label={t('dashboards.history.restoreOne', { value: formatNumber(one.version) })}
                        onClick={(event) => {
                          pressed.current = event.currentTarget;
                          void restore(one.version);
                        }}
                        style={{ flexShrink: 0 }}
                      >
                        {t('dashboards.history.restore')}
                      </LoadingButton>
                    )}
                  </Flex>
                </li>
              ))}
            </ul>
          ) : null}
          <Flex justify="end" mt="4">
            <Dialog.Close><Button variant="soft" color="gray" className="touch-size" disabled={restoring !== null}>{t('dashboards.history.close')}</Button></Dialog.Close>
          </Flex>
        </Dialog.Content>
      </Dialog.Root>
      <ConsentDialog
        asked={toConfirm}
        definition={dashboard.definition!}
        saving={restoring !== null}
        returnTo={() => pressed.current}
        onCancel={() => setToConfirm(null)}
        onConfirm={(revision) => void restore(toConfirm!.old, revision)}
      />
    </>
  );
}
