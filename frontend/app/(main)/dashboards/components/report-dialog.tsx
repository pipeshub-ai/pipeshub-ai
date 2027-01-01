'use client';

import { useState } from 'react';
import { useRouter } from 'next/navigation';
import { Flex, Text } from '@radix-ui/themes';
import type { TFunction } from 'i18next';
import { useTranslation } from 'react-i18next';
import { reportHref } from '@/app/(main)/artifacts/report/report';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ConfirmationDialog } from '@/workspace/components';
import { DashboardsApi } from '../api';
import type { DashboardDefinition, MadeReport, OnlyForMaker } from '../types';
import { viewerTimezone } from '../use-open-dashboard';

interface Refusal {
  statusCode?: number;
  reasonCode?: string;
}

/** Why there is no report, in this page's own words: the server's can hold a word of the dashboard. */
function refused({ statusCode, reasonCode }: Refusal, t: TFunction): string {
  switch (reasonCode) {
    case 'too_many_records':
      return t('dashboards.report.tooManyRecords');
    case 'records_changed':
      return t('dashboards.report.recordsChanged');
    case 'version_changed':
      return t('dashboards.report.versionChanged');
    case 'newer_version':
      return t('dashboards.page.newer');
  }
  if (statusCode === 429) return t('dashboards.report.busy');
  if (statusCode === 403 || statusCode === 404) return t('dashboards.page.denied');
  // No answer, or none in time: it may be there. Pressed again without looking, there would be two.
  if (statusCode === undefined || statusCode === 502 || statusCode === 504) return t('dashboards.report.notKnown');
  return t('dashboards.report.failed');
}

/** Each reason once, and by the title of its tile. */
export function whyOnlyForMaker(why: OnlyForMaker[], titleOf: (tile: string) => string | undefined, t: TFunction): string[] {
  const lines = why.map(({ reason, tile }) => {
    const title = (tile && titleOf(tile)) || t('dashboards.tile.untitled');
    switch (reason) {
      case 'no_records':
        return t('dashboards.report.whyNoRecords');
      case 'too_many_records':
        return t('dashboards.report.whyTooMany');
      case 'zero':
        return t('dashboards.report.whyZero', { title });
      case 'parents_not_named':
        return t('dashboards.report.whyParents', { title });
      default:
        return tile ? t('dashboards.report.whyUnfinished', { title }) : t('dashboards.report.whyOther');
    }
  });
  return [...new Set(lines)];
}

export function Why({ lines }: { lines: string[] }) {
  return (
    <ul style={{ margin: 0, paddingInlineStart: 'var(--space-4)' }}>
      {lines.map((line) => (
        <li key={line}><Text size="2" style={{ color: 'var(--text-secondary)', overflowWrap: 'anywhere' }}>{line}</Text></li>
      ))}
    </ul>
  );
}

export interface ReportDialogProps {
  open: boolean;
  dashboard: { id: string; version: number; definition: Pick<DashboardDefinition, 'tiles'> };
  onClose: () => void;
}

/** Says what is kept before it is kept, and who can open it as soon as that is known. */
export function ReportDialog({ open, dashboard, onClose }: ReportDialogProps) {
  const { t } = useTranslation();
  const router = useRouter();
  const [making, setMaking] = useState(false);
  const [made, setMade] = useState<MadeReport | null>(null);
  const [failure, setFailure] = useState<string | null>(null);

  // While one is made the dialog takes no second press and does not close.
  const make = async () => {
    setMaking(true);
    setFailure(null);
    try {
      setMade(await DashboardsApi.report(dashboard.id, dashboard.version, viewerTimezone()));
    } catch (error) {
      setFailure(refused((error ?? {}) as Refusal, t));
    } finally {
      setMaking(false);
    }
  };
  const close = () => {
    setMade(null);
    setFailure(null);
    onClose();
  };
  const why = whyOnlyForMaker(made?.onlyForMaker ?? [], (id) => dashboard.definition.tiles.find((tile) => tile.id === id)?.title, t);

  return (
    <ConfirmationDialog
      open={open}
      onOpenChange={(next) => {
        if (!next) close();
      }}
      title={made ? t('dashboards.report.made') : t('dashboards.report.save')}
      message={(
        <Flex direction="column" gap="2" aria-live="polite">
          {made ? (
            <>
              <Text size="2">{why.length > 0 ? t('dashboards.report.onlyYou') : t('dashboards.report.shareable')}</Text>
              {why.length > 0 ? <Why lines={why} /> : null}
            </>
          ) : (
            <>
              <Text size="2">{t('dashboards.report.what')}</Text>
              <Text size="2">{t('dashboards.report.erased')}</Text>
            </>
          )}
          {failure ? (
            <Flex align="start" gap="2" role="alert">
              <MaterialIcon name="warning" size={18} color="var(--amber-11)" style={{ flexShrink: 0, marginTop: 1 }} />
              <Text size="2" style={{ color: 'var(--text-primary)' }}>{failure}</Text>
            </Flex>
          ) : null}
        </Flex>
      )}
      confirmLabel={made ? t('dashboards.report.open') : t('dashboards.report.confirm')}
      cancelLabel={made ? t('common.close') : t('action.cancel')}
      confirmVariant="primary"
      isLoading={making}
      confirmLoadingLabel={t('dashboards.report.making')}
      onConfirm={() => (made ? router.push(reportHref(made.id)) : void make())}
      returnFocus
    />
  );
}
