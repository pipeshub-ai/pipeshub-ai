'use client';

import { useTranslation } from 'react-i18next';
import { ConfirmationDialog } from '@/app/(main)/workspace/components/confirmation-dialog';

interface LeaveProjectDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  projectName: string;
  onConfirm: () => Promise<void>;
  isLeaving?: boolean;
}

/** Confirms a member giving up their own access to a project. */
export function LeaveProjectDialog({ open, onOpenChange, projectName, onConfirm, isLeaving = false }: LeaveProjectDialogProps) {
  const { t } = useTranslation();
  return (
    <ConfirmationDialog
      open={open}
      onOpenChange={onOpenChange}
      title={t('chat.projects.leaveDialog.title', { name: projectName })}
      message={t('chat.projects.leaveDialog.description')}
      confirmLabel={t('chat.projects.leaveProject')}
      cancelLabel={t('action.cancel')}
      confirmLoadingLabel={t('chat.projects.leaveDialog.leaving')}
      isLoading={isLeaving}
      onConfirm={() => void onConfirm()}
    />
  );
}
