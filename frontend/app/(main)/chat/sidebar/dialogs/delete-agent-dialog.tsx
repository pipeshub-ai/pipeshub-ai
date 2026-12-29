'use client';

import { Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { TypedDeleteDialog } from '@/app/components/ui/typed-delete-dialog';

interface DeleteAgentDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onConfirm: () => Promise<void>;
  agentName: string;
  isDeleting?: boolean;
}

/**
 * Delete confirmation for an agent — same “type DELETE” pattern as {@link DeleteChatDialog}.
 */
export function DeleteAgentDialog({
  open,
  onOpenChange,
  onConfirm,
  agentName,
  isDeleting = false,
}: DeleteAgentDialogProps) {
  const { t } = useTranslation();
  return (
    <TypedDeleteDialog
      open={open}
      onOpenChange={onOpenChange}
      onConfirm={onConfirm}
      title={t('chat.deleteAgentConfirm')}
      description={
        <>
          {t('chat.deleteAgentDescription')}{' '}
          <Text weight="medium" style={{ color: 'var(--text-primary)' }}>
            &apos;{agentName}&apos;
          </Text>{' '}
          {t('chat.deleteAgentWarning')}
        </>
      }
      isDeleting={isDeleting}
    />
  );
}
