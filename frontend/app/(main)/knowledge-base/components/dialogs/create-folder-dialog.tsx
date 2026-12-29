'use client';

import React, { useState, useEffect } from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Button } from '@/app/components/ui/button';
import { FolderIcon } from '@/app/components/ui';
import { useTranslation } from 'react-i18next';
import { FormField, LabeledTextField } from '@/app/(main)/workspace/components/form-field';

export interface CreateFolderDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onSubmit: (name: string, description: string) => void;
  isCreating?: boolean;
  isCollection?: boolean;
  parentFolderName?: string;
  /** Why the typed name is refused (a path separator, a name already used), or null. */
  validateName?: (name: string) => string | null;
}

export function CreateFolderDialog({
  open,
  onOpenChange,
  onSubmit,
  isCreating = false,
  isCollection = false,
  parentFolderName,
  validateName,
}: CreateFolderDialogProps) {
  const { t } = useTranslation();
  const [title, setTitle] = useState('');
  const [description, setDescription] = useState('');

  // Reset form when dialog closes
  useEffect(() => {
    if (!open) {
      setTitle('');
      setDescription('');
    }
  }, [open]);

  // Only a name being typed is checked. Once Create is pressed the new collection
  // joins the list this checks against while the dialog, closing, still holds the
  // name, so a check then would call it taken for a moment.
  const nameError =
    open && !isCreating && title.trim() ? validateName?.(title.trim()) ?? null : null;

  const handleSubmit = () => {
    if (title.trim() && !nameError) {
      onSubmit(title.trim(), description.trim());
    }
  };

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'Enter' && title.trim() && !isCreating) {
      handleSubmit();
    }
  };

  return (
    <AppDialog
      open={open}
      onOpenChange={onOpenChange}
      title={isCollection ? t('dialog.createCollection') : t('dialog.newFolder')}
      description={
        parentFolderName && (
          <Flex as="span" align="center" gap="1">
            <span style={{ flexShrink: 0 }}>{t('dialog.in')}</span>
            <FolderIcon variant="default" size={16} color="var(--emerald-11)" />
            <Text truncate title={parentFolderName}>{parentFolderName}</Text>
          </Flex>
        )
      }
      footer={
        <>
          <Button intent="secondary" onClick={() => onOpenChange(false)} disabled={isCreating}>
            {t('action.cancel')}
          </Button>
          <Button
            onClick={handleSubmit}
            disabled={!title.trim() || !!nameError}
            loading={isCreating}
            loadingLabel={t('action.creating')}
          >
            {t('action.create')}
          </Button>
        </>
      }
    >
      <Flex direction="column" gap="4">
        <FormField label={t('form.title')} error={nameError ?? undefined}>
          <LabeledTextField
            size="2"
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            onKeyDown={handleKeyDown}
            placeholder={t('kb.createDialog.titlePlaceholder')}
            autoFocus
          />
        </FormField>
        <FormField label={t('form.description')}>
          <LabeledTextField
            size="2"
            value={description}
            onChange={(e) => setDescription(e.target.value)}
            onKeyDown={handleKeyDown}
            placeholder={t('kb.createDialog.descriptionPlaceholder')}
          />
        </FormField>
      </Flex>
    </AppDialog>
  );
}
