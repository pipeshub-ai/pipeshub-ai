'use client';

import React, { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Button } from '@/app/components/ui/button';
import { FormField, LabeledTextField } from '@/app/(main)/workspace/components/form-field';
import { getUserFacingErrorMessage, isProcessedError } from '@/lib/api/api-error';
import { ProfileApi, getUserIdFromToken, getUserEmailFromToken } from '@/app/(main)/workspace/profile/api';

// ========================================
// Types
// ========================================

export interface FullNameDialogProps {
  /** Controls visibility — set to true when user has no fullName */
  open: boolean;
  /** Called with the saved fullName so the parent can update the store */
  onSuccess: (fullName: string) => void;
}

// ========================================
// Component
// ========================================

/**
 * FullNameDialog — blocking modal that requires the user to set their full name
 * before continuing. It cannot be dismissed without saving a valid name.
 */
export function FullNameDialog({ open, onSuccess }: FullNameDialogProps) {
  const { t } = useTranslation();
  const [fullName, setFullName] = useState('');
  const [error, setError] = useState<string | undefined>(undefined);
  const [isSubmitting, setIsSubmitting] = useState(false);

  // ── Handlers ─────────────────────────────────────────────────────────────

  const handleSubmit = async () => {
    const trimmed = fullName.trim();
    if (!trimmed) {
      setError(t('fullNameDialog.required'));
      return;
    }
    if (trimmed.length < 2) {
      setError(t('fullNameDialog.tooShort'));
      return;
    }

    setIsSubmitting(true);
    setError(undefined);

    try {
      const userId = getUserIdFromToken();
      const email = getUserEmailFromToken();

      if (!userId) {
        setError(t('fullNameDialog.noUser'));
        return;
      }

      await ProfileApi.updateUser(userId, {
        fullName: trimmed,
        ...(email ? { email } : {}),
      });

      onSuccess(trimmed);
    } catch (err) {
      // The server's reason when it wrote one for a reader (a name it refused), else the generic line.
      setError(isProcessedError(err) ? getUserFacingErrorMessage(err, t('fullNameDialog.saveFailed')) : t('fullNameDialog.saveFailed'));
    } finally {
      setIsSubmitting(false);
    }
  };

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'Enter' && !isSubmitting) {
      void handleSubmit();
    }
  };

  // Intentionally prevent closing: onOpenChange is a no-op so Escape / outside
  // clicks cannot dismiss the dialog until the name is saved.
  const handleOpenChange = () => {};

  // ── Render ───────────────────────────────────────────────────────────────

  return (
    <AppDialog
      open={open}
      onOpenChange={handleOpenChange}
      closeButton={false}
      title={t('fullNameDialog.title')}
      description={t('fullNameDialog.description')}
      footer={
        <Button
          type="button"
          onClick={() => void handleSubmit()}
          disabled={!fullName.trim()}
          loading={isSubmitting}
          loadingLabel={t('common.saving')}
        >
          {t('fullNameDialog.submit')}
        </Button>
      }
    >
      <FormField label={t('fullNameDialog.label')} error={error}>
        <LabeledTextField
          placeholder={t('fullNameDialog.placeholder')}
          value={fullName}
          maxLength={100}
          onChange={(e) => {
            setFullName(e.target.value);
            if (error) setError(undefined);
          }}
          onKeyDown={handleKeyDown}
          disabled={isSubmitting}
          autoFocus
        />
      </FormField>
    </AppDialog>
  );
}
