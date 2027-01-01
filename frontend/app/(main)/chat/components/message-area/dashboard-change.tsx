'use client';

import { useMemo, useRef, useState } from 'react';
import Link from 'next/link';
import { Button, Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { DashboardsApi } from '@/app/(main)/dashboards/api';
import { changesOf, type Change } from '@/app/(main)/dashboards/changes';
import { dashboardHref } from '@/app/(main)/dashboards/components';
import { ConsentDialog } from '@/app/(main)/dashboards/components/consent-dialog';
import { canChange } from '@/app/(main)/dashboards/edit';
import { readersAsked, reasonOf } from '@/app/(main)/dashboards/sharing-words';
import type { DashboardDefinition, OwnDashboard, ReadersAsked, SaveRequest } from '@/app/(main)/dashboards/types';
import { useOneDashboard } from '@/app/(main)/dashboards/use-one-dashboard';
import { dashboardProblemIn } from '../../attached-dashboard';
import { LoadingButton } from '@/app/components/ui/loading-button';

const Line = ({ children, alert }: { children: string; alert?: boolean }) => (
  <Text as="p" size="2" role={alert ? 'alert' : undefined} style={{ margin: 0, color: alert ? 'var(--red-11)' : 'var(--text-primary)' }}>{children}</Text>
);

function Differences({ changes }: { changes: Change[] }) {
  const { t } = useTranslation();
  return (
    <div>
      <Text as="p" size="1" weight="medium" style={{ margin: 0, color: 'var(--text-secondary)' }}>{t('dashboards.change.heading')}</Text>
      <ul style={{ margin: 0, paddingInlineStart: 'var(--space-4)' }}>
        {changes.map((change, place) => (
          // The list is made once from two definitions and never reordered.
          <Text asChild key={place} size="2" style={{ color: 'var(--text-primary)', overflowWrap: 'anywhere' }}>
            <li dir="auto">{t(`dashboards.change.${change.kind}`, { ...change })}</li>
          </Text>
        ))}
      </ul>
    </div>
  );
}

type Saving = 'idle' | 'sending' | 'failed' | 'refused' | 'saved';

export interface DashboardChangeProps {
  dashboardId: string;
  baseVersion: number;
  /** As it was suggested, sent back word for word. */
  definition: Record<string, unknown>;
  suggestedIn: SaveRequest['suggestedIn'];
  /** Every tile has its answer, and the chat's is written: only then can it be judged and named. */
  ready: boolean;
  /** Every tile says what it counts: nothing is saved without that. */
  described: boolean;
  /** Offers it as a dashboard of its own, for when the one it was made for is gone. */
  onGone: () => void;
}

/** What a suggestion changes in a dashboard the person has, and Save changes. It never saves over what somebody saved since. */
export function DashboardChange({ dashboardId, baseVersion, definition, suggestedIn, ready, described, onGone }: DashboardChangeProps) {
  const { t } = useTranslation();
  const { one, again } = useOneDashboard(dashboardId);
  const [saving, setSaving] = useState<Saving>('idle');
  const [asked, setAsked] = useState<ReadersAsked | null>(null);
  const saveButton = useRef<HTMLButtonElement>(null);
  const now: OwnDashboard | null = one.phase === 'open' ? one.dashboard : null;
  const next = definition as unknown as DashboardDefinition;
  const changes = useMemo(
    () => (now?.definition?.queries ? changesOf(now.definition, next, t('dashboards.tile.untitled'), now.version === baseVersion) : null),
    [now, next, t, baseVersion],
  );

  const save = async (confirmAudience?: number) => {
    if (!now) return;
    setSaving('sending');
    try {
      await DashboardsApi.save(dashboardId, {
        // The version it was made from, not the one just read: a save over a later one has to be refused.
        version: baseVersion,
        shareRevision: confirmAudience ?? now.shareRevision,
        definition,
        ...(confirmAudience === undefined ? {} : { confirmAudience }),
        ...(suggestedIn ? { suggestedIn } : {}),
      });
      setAsked(null);
      setSaving('saved');
    } catch (error) {
      const readers = readersAsked(error);
      setAsked(readers);
      const { statusCode } = (error ?? {}) as { statusCode?: number };
      if (readers) setSaving('idle');
      else if (statusCode === 404 || reasonOf(error) === 'version_changed') {
        setSaving('idle');
        again();
      } else setSaving(statusCode === 400 || statusCode === 422 ? 'refused' : 'failed');
    }
  };

  const open = (
    <Button asChild variant="soft" size="1" className="touch-size">
      <Link href={dashboardHref(dashboardId)}>{t('dashboards.card.open')}</Link>
    </Button>
  );
  if (saving === 'saved' || changes?.length === 0) {
    return (
      <Flex align="center" gap="3" wrap="wrap">
        <Text role="status" size="2" style={{ color: 'var(--text-primary)' }}>{t('dashboards.change.saved')}</Text>
        {open}
      </Flex>
    );
  }
  if (one.phase === 'loading') return null;
  if (one.phase === 'gone') {
    return (
      <>
        <Line>{t('dashboards.change.gone')}</Line>
        {ready ? <Button variant="soft" color="gray" size="1" className="touch-size" onClick={onGone} style={{ alignSelf: 'flex-start' }}>{t('dashboards.change.keepAsNew')}</Button> : null}
      </>
    );
  }
  if (!now) {
    return (
      <>
        <Line>{t('dashboards.page.loadFailed')}</Line>
        <Button variant="soft" color="gray" size="1" className="touch-size" onClick={again} style={{ alignSelf: 'flex-start' }}>{t('action.tryAgain')}</Button>
      </>
    );
  }
  if (now.version !== baseVersion) {
    return (
      <Flex align="center" gap="3" wrap="wrap">
        <Line>{t('dashboards.change.changedSince')}</Line>
        {open}
      </Flex>
    );
  }
  const problem = dashboardProblemIn(now);
  const savable = ready && canChange(now) && saving !== 'refused';
  return (
    <>
      {changes ? <Differences changes={changes} /> : null}
      {!canChange(now) ? <Line>{t(problem ? `dashboards.chat.${problem}` : 'dashboards.change.notNow')}</Line> : null}
      {saving === 'failed' ? <Line alert>{t('dashboards.edit.failed')}</Line> : null}
      {saving === 'refused' ? <Line alert>{t('dashboards.card.changed')}</Line> : null}
      {savable && !described ? <Line>{t('dashboards.tile.notDescribed')}</Line> : null}
      {savable && described ? (
        <LoadingButton
          ref={saveButton} size="2" className="touch-size" loading={saving === 'sending'} loadingLabel={t('action.saving')} onClick={() => void save()}
          style={{ alignSelf: 'flex-start' }}
        >
          {t('dashboards.change.save')}
        </LoadingButton>
      ) : null}
      <ConsentDialog asked={asked} definition={now.definition ?? next} saving={saving === 'sending'} returnTo={() => saveButton.current} onCancel={() => setAsked(null)} onConfirm={(revision) => void save(revision)} />
    </>
  );
}
