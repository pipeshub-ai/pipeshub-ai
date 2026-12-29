'use client';

import { Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { ConfirmationDialog } from '@/app/(main)/workspace/components/confirmation-dialog';

interface DeleteProjectDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onConfirm: () => Promise<void>;
  isDeleting?: boolean;
  /** Shown under the title so the owner can see which project goes. */
  projectName?: string;
}

/**
 * Confirmation dialog for deleting a project. Its chats are unlinked, not
 * deleted, but its uploaded files (the hidden linked Collection) go with it
 * and every member loses access — the copy says so.
 */
export function DeleteProjectDialog({
  open,
  onOpenChange,
  onConfirm,
  isDeleting = false,
  projectName,
}: DeleteProjectDialogProps) {
  const { t } = useTranslation();

  return (
    <ConfirmationDialog
      open={open}
      onOpenChange={onOpenChange}
      title={t('chat.projects.deleteDialog.title')}
      message={
        <Flex direction="column" gap="3">
          {projectName ? (
            <Text size="2" weight="medium" style={{ color: 'var(--text-primary)', overflowWrap: 'anywhere' }}>
              {projectName}
            </Text>
          ) : null}
          <Text as="p" size="2">
            {t('chat.projects.deleteDialog.description')}
          </Text>
          <ul style={{ margin: 0, paddingLeft: 'var(--space-5)' }}>
            <li>{t('chat.projects.deleteDialog.filesDeleted')}</li>
            <li>{t('chat.projects.deleteDialog.membersLoseAccess')}</li>
            <li>{t('chat.projects.deleteDialog.chatsDeleted')}</li>
          </ul>
        </Flex>
      }
      confirmLabel={t('chat.projects.deleteDialog.confirm')}
      cancelLabel={t('action.cancel')}
      confirmLoadingLabel={t('chat.projects.deleteDialog.deleting')}
      isLoading={isDeleting}
      onConfirm={() => void onConfirm()}
    />
  );
}
