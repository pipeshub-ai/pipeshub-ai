'use client';

import React, { useState, useCallback, useEffect, useId, useRef } from 'react';
import { Box, Button, Callout, Dialog, Flex, Text, TextArea, TextField, VisuallyHidden } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { LoadingButton } from '@/app/components/ui/loading-button';
import { ProjectApi } from '@/chat/project-api';
import { getUserFacingErrorMessage } from '@/lib/api/api-error';
import type { ProjectDetail } from '@/chat/project-types';
import {
  CharCount,
  LabeledField,
  PROJECT_DESCRIPTION_MAX,
  PROJECT_INSTRUCTIONS_MAX,
  PROJECT_NAME_MAX,
} from './project-form-fields';

export interface CreateProjectDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onCreated: (project: ProjectDetail) => void;
}

export function CreateProjectDialog({ open, onOpenChange, onCreated }: CreateProjectDialogProps) {
  const { t } = useTranslation();
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [instructions, setInstructions] = useState('');
  const [creating, setCreating] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [nameError, setNameError] = useState(false);
  const createRef = useRef(false);
  const fieldId = useId();
  const nameId = `${fieldId}-name`;
  const nameErrorId = `${fieldId}-name-error`;
  const nameCountId = `${fieldId}-name-count`;
  const descriptionId = `${fieldId}-description`;
  const descriptionCountId = `${fieldId}-description-count`;
  const instructionsId = `${fieldId}-instructions`;
  const instructionsCountId = `${fieldId}-instructions-count`;

  useEffect(() => {
    if (!open) {
      setName('');
      setDescription('');
      setInstructions('');
      setCreating(false);
      setError(null);
      setNameError(false);
      createRef.current = false;
    }
  }, [open]);

  const handleOpenChange = useCallback(
    (next: boolean) => {
      if (!next && creating) return;
      onOpenChange(next);
    },
    [creating, onOpenChange],
  );

  const handleCreate = useCallback(async () => {
    if (createRef.current) return;
    const trimmedName = name.trim();
    if (!trimmedName) {
      setNameError(true);
      return;
    }
    setNameError(false);
    setError(null);
    createRef.current = true;
    setCreating(true);
    try {
      const project = await ProjectApi.create({
        name: trimmedName,
        ...(description.trim() ? { description: description.trim() } : {}),
        ...(instructions.trim() ? { instructions: instructions.trim() } : {}),
      });
      onCreated(project);
      onOpenChange(false);
    } catch (e: unknown) {
      // `apiClient` rejects with a ProcessedError (its `message` is the server's reason), not an axios error.
      setError(getUserFacingErrorMessage(e, t('chat.projects.createDialog.createFailed')));
      createRef.current = false;
    } finally {
      setCreating(false);
    }
  }, [name, description, instructions, onCreated, onOpenChange, t]);

  return (
    <Dialog.Root open={open} onOpenChange={handleOpenChange}>
      <Dialog.Content
        style={{ maxWidth: '28rem', width: '100%', padding: 'var(--space-5)' }}
        onInteractOutside={(e) => e.preventDefault()}
      >
        <VisuallyHidden>
          <Dialog.Title>{t('chat.projects.createDialog.title')}</Dialog.Title>
        </VisuallyHidden>

        <Flex direction="column" gap="4">
          <Flex align="center" gap="3">
            <Box
              style={{
                width: 36,
                height: 36,
                borderRadius: 'var(--radius-2)',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                background: 'var(--accent-3)',
                border: '1px solid var(--accent-6)',
                flexShrink: 0,
              }}
            >
              <MaterialIcon name="folder" size={20} style={{ color: 'var(--accent-11)' }} />
            </Box>
            <Text size="4" weight="bold" style={{ color: 'var(--olive-12)' }}>
              {t('chat.projects.createDialog.title')}
            </Text>
          </Flex>

          <Flex data-tour="project-form" direction="column" gap="4">
            <LabeledField
              id={nameId}
              label={t('chat.projects.createDialog.nameLabel')}
              error={nameError ? t('chat.projects.createDialog.nameRequired') : null}
              errorId={nameErrorId}
              counter={<CharCount id={nameCountId} length={name.length} max={PROJECT_NAME_MAX} />}
            >
              <TextField.Root
                id={nameId}
                placeholder={t('chat.projects.createDialog.namePlaceholder')}
                value={name}
                onChange={(e) => {
                  setName(e.target.value);
                  if (nameError) setNameError(false);
                  if (error) setError(null);
                }}
                disabled={creating}
                autoFocus
                required
                maxLength={PROJECT_NAME_MAX}
                aria-invalid={nameError || undefined}
                aria-describedby={`${nameErrorId} ${nameCountId}`}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && !e.shiftKey) void handleCreate();
                }}
                style={nameError ? { outline: '2px solid var(--red-8)' } : {}}
              />
            </LabeledField>

            <LabeledField
              id={descriptionId}
              label={t('chat.projects.createDialog.descriptionLabel')}
              counter={<CharCount id={descriptionCountId} length={description.length} max={PROJECT_DESCRIPTION_MAX} />}
            >
              <TextArea
                id={descriptionId}
                placeholder={t('chat.projects.createDialog.descriptionPlaceholder')}
                value={description}
                onChange={(e) => setDescription(e.target.value)}
                disabled={creating}
                rows={2}
                maxLength={PROJECT_DESCRIPTION_MAX}
                aria-describedby={descriptionCountId}
                style={{ resize: 'vertical' }}
              />
            </LabeledField>
          </Flex>

          <LabeledField
            id={instructionsId}
            label={t('chat.projects.createDialog.instructionsLabel')}
            counter={<CharCount id={instructionsCountId} length={instructions.length} max={PROJECT_INSTRUCTIONS_MAX} />}
          >
            <TextArea
              id={instructionsId}
              placeholder={t('chat.projects.createDialog.instructionsPlaceholder')}
              value={instructions}
              onChange={(e) => setInstructions(e.target.value)}
              disabled={creating}
              rows={4}
              maxLength={PROJECT_INSTRUCTIONS_MAX}
              aria-describedby={instructionsCountId}
              style={{ resize: 'vertical' }}
            />
          </LabeledField>

          {error && (
            <Callout.Root color="red" variant="soft" size="2">
              <Callout.Icon>
                <MaterialIcon name="error" size={16} />
              </Callout.Icon>
              <Callout.Text size="2">{error}</Callout.Text>
            </Callout.Root>
          )}

          <Flex gap="2" justify="end">
            <Button
              type="button"
              variant="outline"
              color="gray"
              size="2"
              onClick={() => onOpenChange(false)}
              disabled={creating}
            >
              {t('action.cancel')}
            </Button>
            <LoadingButton
              type="button"
              size="2"
              color="jade"
              onClick={() => void handleCreate()}
              loading={creating}
              loadingLabel={t('chat.projects.createDialog.creating')}
            >
              {t('chat.projects.createDialog.create')}
            </LoadingButton>
          </Flex>
        </Flex>
      </Dialog.Content>
    </Dialog.Root>
  );
}
