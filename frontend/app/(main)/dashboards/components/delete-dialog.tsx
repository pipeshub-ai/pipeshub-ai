'use client';

import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { ConfirmationDialog } from '@/workspace/components';
import { toast } from '@/lib/store/toast-store';
import { DashboardsApi } from '../api';

export interface ToDelete {
  id: string;
  title: string;
}

export function DeleteDialog({ dashboard, onClose, onDeleted }: { dashboard: ToDelete | null; onClose: () => void; onDeleted: (id: string) => void }) {
  const { t } = useTranslation();
  const [deleting, setDeleting] = useState(false);

  const confirm = async () => {
    if (!dashboard || deleting) return;
    setDeleting(true);
    try {
      await DashboardsApi.remove(dashboard.id);
      toast.success(t('dashboards.delete.done'));
      onDeleted(dashboard.id);
    } catch (error) {
      // 404: it is already gone.
      if ((error as { statusCode?: number }).statusCode === 404) {
        toast.success(t('dashboards.delete.done'));
        onDeleted(dashboard.id);
      } else toast.error(t('dashboards.delete.failed'));
    } finally {
      setDeleting(false);
      onClose();
    }
  };

  return (
    <ConfirmationDialog
      open={dashboard !== null}
      onOpenChange={(open) => {
        if (!open && !deleting) onClose();
      }}
      title={t('dashboards.delete.title')}
      message={t('dashboards.delete.message', { name: dashboard?.title ?? '' })}
      confirmLabel={t('action.delete')}
      cancelLabel={t('action.cancel')}
      confirmVariant="danger"
      isLoading={deleting}
      confirmLoadingLabel={t('action.deleting')}
      returnFocus
      onConfirm={() => void confirm()}
    />
  );
}
