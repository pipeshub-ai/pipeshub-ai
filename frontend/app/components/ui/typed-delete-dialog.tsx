'use client';

import React, { useId, useState } from 'react';
import { Flex, Text, TextField } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { matchesConfirmationKeyword } from '@/lib/utils/validators';
import { AppDialog } from './app-dialog';
import { Button } from './button';

export interface TypedDeleteDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onConfirm: () => Promise<void> | void;
  /** The visible question, which is also the dialog's accessible name. */
  title: string;
  /** What will be deleted; the dialog's accessible description. */
  description: React.ReactNode;
  /** A line under the description, in the same block. */
  note?: React.ReactNode;
  /** Shown between the description and the typed confirmation (a warning). */
  children?: React.ReactNode;
  /** The destructive button's text; "Delete" when omitted. */
  confirmLabel?: string;
  isDeleting?: boolean;
}

/** A delete that the person confirms by typing the delete keyword (chats, collections, folders, files). */
export function TypedDeleteDialog({
  open,
  onOpenChange,
  onConfirm,
  title,
  description,
  note,
  children,
  confirmLabel,
  isDeleting = false,
}: TypedDeleteDialogProps) {
  const { t } = useTranslation();
  const confirmId = useId();
  const [confirmText, setConfirmText] = useState('');
  const deleteKeyword = t('dialog.deleteKeyword', { defaultValue: 'DELETE' });
  const isConfirmed = matchesConfirmationKeyword(confirmText, deleteKeyword);

  const handleOpenChange = (next: boolean) => {
    if (!next) setConfirmText('');
    onOpenChange(next);
  };

  const handleConfirm = async () => {
    if (isConfirmed && !isDeleting) await onConfirm();
  };

  return (
    <AppDialog
      open={open}
      onOpenChange={handleOpenChange}
      title={title}
      description={description}
      busy={isDeleting}
      footer={
        <>
          <Button intent="secondary" onClick={() => handleOpenChange(false)} disabled={isDeleting}>
            {t('action.cancel')}
          </Button>
          <Button
            intent="danger"
            onClick={handleConfirm}
            disabled={!isConfirmed}
            loading={isDeleting}
            loadingLabel={t('action.deleting')}
          >
            {confirmLabel ?? t('action.delete')}
          </Button>
        </>
      }
    >
      <Flex direction="column" gap="4">
        {note}
        {children}
        <Flex direction="column" gap="2">
          <Text as="label" htmlFor={confirmId} size="2" weight="medium">
            {t('dialog.typeDeleteToConfirm', { keyword: deleteKeyword })}
          </Text>
          <TextField.Root
            id={confirmId}
            placeholder={deleteKeyword}
            value={confirmText}
            autoComplete="off"
            onChange={(e) => setConfirmText(e.target.value)}
          />
        </Flex>
      </Flex>
    </AppDialog>
  );
}
