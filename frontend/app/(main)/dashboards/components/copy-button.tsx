'use client';

import { useRef, useState } from 'react';
import { useRouter } from 'next/navigation';
import { Button } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { newRequestKey } from '@/app/(main)/support/utils';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { toast } from '@/lib/store/toast-store';
import { DashboardsApi } from '../api';
import { reasonOf } from '../sharing-words';
import type { SharedDashboard } from '../types';
import { dashboardHref } from './dashboards-list';

const addressNow = (): string => window.location.pathname + window.location.search;

/**
 * Makes the person's own dashboard of one that is shared with them, from the version on the page, and opens it. Somebody who has gone
 * to another page meanwhile stays there, and the notice opens the copy.
 */
export function CopyButton({ dashboard, onOutdated }: { dashboard: SharedDashboard; onOutdated: () => void }) {
  const { t } = useTranslation();
  const router = useRouter();
  const [copying, setCopying] = useState(false);
  // The same until the server has answered, so that a copy whose answer was lost is not made twice.
  const key = useRef<string | null>(null);

  const copy = async () => {
    if (copying) return;
    setCopying(true);
    const from = addressNow();
    key.current ??= newRequestKey();
    try {
      const { id } = await DashboardsApi.copy(dashboard.id, dashboard.version, key.current);
      const open = () => router.push(dashboardHref(id));
      const stayed = addressNow() === from;
      toast.success(t('dashboards.shared.copied'), stayed ? undefined : { action: { label: t('dashboards.card.open'), onClick: open } });
      if (stayed) open();
    } catch (error) {
      const { statusCode = 0 } = (error ?? {}) as { statusCode?: number };
      if (statusCode >= 400 && statusCode < 500) key.current = null;
      const reason = reasonOf(error);
      if (reason === 'too_many_dashboards') toast.error(t('dashboards.shared.copyTooMany'));
      else if (reason === 'newer_version') toast.error(t('dashboards.page.newer'));
      else toast.error(t(reason === 'version_changed' ? 'dashboards.shared.copyChanged' : 'dashboards.shared.copyFailed'));
      // Changed, or no longer shared: the page reads it again and says which.
      if (reason === 'version_changed' || reason === 'newer_version' || statusCode === 404) onOutdated();
    } finally {
      setCopying(false);
    }
  };

  return (
    <Button variant="soft" color="gray" size="1" className="touch-size" aria-disabled={copying || undefined} onClick={() => void copy()}>
      <MaterialIcon name="content_copy" size={14} />
      {t('dashboards.shared.copy')}
    </Button>
  );
}
