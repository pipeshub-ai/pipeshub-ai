'use client';

import { useRef, useState } from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { LoadingButton } from '@/app/components/ui/loading-button';
import { toast } from '@/lib/store/toast-store';
import { DashboardsApi } from '../api';
import { readersAsked, reasonOf } from '../sharing-words';
import type { OwnDashboard, ReadersAsked } from '../types';
import { ConsentDialog } from './consent-dialog';

/** For a dashboard that names something its owner cannot open: says so, and takes it out when they want to change it again. */
export function TakeOut({ dashboard, onReload }: { dashboard: OwnDashboard; onReload: () => void }) {
  const { t } = useTranslation();
  const [saving, setSaving] = useState(false);
  const [toConfirm, setToConfirm] = useState<ReadersAsked | null>(null);
  const button = useRef<HTMLButtonElement>(null);

  const takeOut = async (confirmAudience?: number) => {
    if (saving) return;
    setSaving(true);
    try {
      await DashboardsApi.takeOutUnseen(dashboard.id, { version: dashboard.version, shareRevision: dashboard.shareRevision, confirmAudience });
      onReload();
    } catch (error) {
      const { statusCode = 0 } = (error ?? {}) as { statusCode?: number };
      const asked = readersAsked(error);
      setToConfirm(asked);
      setSaving(false);
      if (asked) return;
      toast.error(t('dashboards.page.takeOutFailed'));
      // Changed, or no longer theirs: the page reads it again and says which.
      if (reasonOf(error) === 'version_changed' || [401, 403, 404].includes(statusCode)) onReload();
    }
  };

  return (
    <Flex align="center" gap="2" wrap="wrap" mb="1" data-print="no">
      <Text size="1" style={{ color: 'var(--text-secondary)' }}>{t('dashboards.page.usesHidden')}</Text>
      <Text size="1" style={{ color: 'var(--text-secondary)' }}>{t('dashboards.page.takeOutHint')}</Text>
      <LoadingButton ref={button} variant="soft" color="gray" size="1" className="touch-size" loading={saving && !toConfirm} onClick={() => void takeOut()}>
        {t('dashboards.page.takeOut')}
      </LoadingButton>
      <ConsentDialog asked={toConfirm} definition={dashboard.definition!} saving={saving} returnTo={() => button.current} onCancel={() => setToConfirm(null)} onConfirm={(revision) => void takeOut(revision)} />
    </Flex>
  );
}
