'use client';

import React, { useState, useCallback, useEffect, useId, useRef } from 'react';
import { Flex, TextArea, TextField } from '@radix-ui/themes';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { useShake } from '@/app/components/ui/use-shake';
import { Notice } from '@/app/components/ui/notice';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';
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
  const nameInputRef = useRef<HTMLInputElement>(null);
  const { ref: nameFieldRef, shake: shakeName } = useShake();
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

  const handleCreate = useCallback(async () => {
    if (createRef.current) return;
    const trimmedName = name.trim();
    if (!trimmedName) {
      setNameError(true);
      nameInputRef.current?.focus();
      shakeName();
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
  }, [name, description, instructions, onCreated, onOpenChange, shakeName, t]);

  return (
    <AppDialog
      open={open}
      onOpenChange={onOpenChange}
      title={t('chat.projects.createDialog.title')}
      busy={creating}
      onInteractOutside={(e) => e.preventDefault()}
      footer={
        <>
          <Button intent="secondary" type="button" onClick={() => onOpenChange(false)} disabled={creating}>
            {t('action.cancel')}
          </Button>
          <Button
            type="button"
            onClick={() => void handleCreate()}
            loading={creating}
            loadingLabel={t('chat.projects.createDialog.creating')}
          >
            {t('chat.projects.createDialog.create')}
          </Button>
        </>
      }
    >
      <Flex direction="column" gap="4">
        <Flex data-tour="project-form" direction="column" gap="4">
          <div ref={nameFieldRef}>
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
                ref={nameInputRef}
                color={nameError ? 'red' : undefined}
                aria-invalid={nameError || undefined}
                aria-describedby={`${nameErrorId} ${nameCountId}`}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && !e.shiftKey) void handleCreate();
                }}
              />
            </LabeledField>
          </div>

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
          <Notice tone="danger" role="alert">
            {error}
          </Notice>
        )}
      </Flex>
    </AppDialog>
  );
}
