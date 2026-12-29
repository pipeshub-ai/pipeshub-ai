'use client';

import React, { useCallback, useEffect, useId, useRef, useState } from 'react';
import { Flex, TextArea, TextField } from '@radix-ui/themes';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { useShake } from '@/app/components/ui/use-shake';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';
import { ProjectApi } from '@/chat/project-api';
import type { ProjectDetail } from '@/chat/project-types';
import { toast } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { CharCount, LabeledField, PROJECT_DESCRIPTION_MAX, PROJECT_NAME_MAX } from './project-form-fields';

export interface EditProjectDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  project: Pick<ProjectDetail, '_id' | 'name' | 'description'>;
  onSaved: (project: ProjectDetail) => void;
}

/** Renames a project and edits its description (editor or owner). */
export function EditProjectDialog({ open, onOpenChange, project, onSaved }: EditProjectDialogProps) {
  const { t } = useTranslation();
  const nameInputRef = useRef<HTMLInputElement>(null);
  const { ref: nameFieldRef, shake: shakeName } = useShake();
  const fieldId = useId();
  const nameId = `${fieldId}-name`;
  const nameErrorId = `${fieldId}-name-error`;
  const nameCountId = `${fieldId}-name-count`;
  const descriptionId = `${fieldId}-description`;
  const descriptionCountId = `${fieldId}-description-count`;
  const [name, setName] = useState(project.name);
  const [description, setDescription] = useState(project.description ?? '');
  const [nameError, setNameError] = useState(false);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (open) {
      setName(project.name);
      setDescription(project.description ?? '');
      setNameError(false);
    }
  }, [open, project.name, project.description]);

  const handleSave = useCallback(async () => {
    if (saving) return;
    const trimmedName = name.trim();
    if (!trimmedName) {
      setNameError(true);
      nameInputRef.current?.focus();
      shakeName();
      return;
    }
    const trimmedDescription = description.trim();
    const patch: { name?: string; description?: string } = {};
    if (trimmedName !== project.name) patch.name = trimmedName;
    if (trimmedDescription !== (project.description ?? '').trim()) patch.description = trimmedDescription;
    if (Object.keys(patch).length === 0) {
      onOpenChange(false);
      return;
    }
    setSaving(true);
    try {
      const updated = await ProjectApi.update(project._id, patch);
      onSaved(updated);
      toast.success(t('chat.projects.editDialog.saved'));
      onOpenChange(false);
    } catch (error) {
      toastApiFailure(error, t('chat.projects.editDialog.saveFailed'));
    } finally {
      setSaving(false);
    }
  }, [saving, name, description, project, onSaved, onOpenChange, shakeName, t]);

  return (
    <AppDialog
      open={open}
      onOpenChange={onOpenChange}
      title={t('chat.projects.editDialog.title')}
      busy={saving}
      footer={
        <>
          <Button intent="secondary" type="button" onClick={() => onOpenChange(false)} disabled={saving}>
            {t('action.cancel')}
          </Button>
          <Button type="button" onClick={() => void handleSave()} loading={saving} loadingLabel={t('chat.projects.workspace.saving')}>
            {t('chat.projects.workspace.save')}
          </Button>
        </>
      }
    >
      <Flex direction="column" gap="4">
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
              value={name}
              required
              maxLength={PROJECT_NAME_MAX}
              disabled={saving}
              autoFocus
              ref={nameInputRef}
              color={nameError ? 'red' : undefined}
              aria-invalid={nameError || undefined}
              aria-describedby={`${nameErrorId} ${nameCountId}`}
              onChange={(e) => {
                setName(e.target.value);
                if (nameError) setNameError(false);
              }}
              onKeyDown={(e) => {
                if (e.key === 'Enter') void handleSave();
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
            value={description}
            placeholder={t('chat.projects.workspace.descriptionPlaceholder')}
            rows={4}
            maxLength={PROJECT_DESCRIPTION_MAX}
            disabled={saving}
            aria-describedby={descriptionCountId}
            onChange={(e) => setDescription(e.target.value)}
            style={{ resize: 'vertical' }}
          />
        </LabeledField>
      </Flex>
    </AppDialog>
  );
}
