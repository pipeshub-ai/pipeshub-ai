'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Button } from '@/app/components/ui/button';
import { Notice } from '@/app/components/ui/notice';
import { FormField, LabeledTextField } from '../../components/form-field';
import { useChangeEmail } from '../hooks/use-change-email';

// ========================================
// Types
// ========================================

export interface ChangeEmailDialogProps {
  /** Controls open/close */
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** The authenticated user's ID — needed to send the verification link. */
  userId: string | null;
  /** Called after the verification link is successfully sent. */
  onSuccess: () => void;
}

// ========================================
// Component
// ========================================

/**
 * ChangeEmailDialog — multi-step modal for changing the user's company email.
 *
 * Views:
 *  - "form"  — enter new email + "Validate"
 *  - "valid" — email is valid; user can send the verification link
 */
export function ChangeEmailDialog({
  open,
  onOpenChange,
  userId,
  onSuccess,
}: ChangeEmailDialogProps) {
  const { t } = useTranslation();
  const {
    view,
    newEmail,
    emailError,
    checkedEmail,
    isLoading,
    sendError,
    setNewEmail,
    setEmailError,
    handleClose,
    handleOpenChange,
    handleValidateEmail,
    handleSendVerification,
  } = useChangeEmail({ userId, onOpenChange, onSuccess });

  return (
    <AppDialog
      open={open}
      onOpenChange={handleOpenChange}
      title={t('workspace.profile.changeEmail.title')}
      description={
        view === 'valid'
          ? t('workspace.profile.changeEmail.validSuccess', { email: checkedEmail })
          : t('workspace.profile.changeEmail.description')
      }
      footer={
        <>
          <Button intent="secondary" type="button" onClick={handleClose} disabled={isLoading}>
            {t('action.cancel')}
          </Button>
          {view === 'valid' ? (
            <Button
              type="button"
              onClick={handleSendVerification}
              loading={isLoading}
              loadingLabel={t('workspace.profile.changeEmail.sending')}
            >
              {t('workspace.profile.changeEmail.sendVerification')}
            </Button>
          ) : (
            <Button
              type="button"
              onClick={handleValidateEmail}
              disabled={!newEmail.trim()}
              loading={isLoading}
              loadingLabel={t('workspace.profile.changeEmail.validating')}
            >
              {t('workspace.profile.changeEmail.validate')}
            </Button>
          )}
        </>
      }
    >
      {view === 'valid' ? (
        sendError && (
          <Notice tone="danger" role="alert">
            {sendError}
          </Notice>
        )
      ) : (
        <FormField
          label={t('workspace.profile.changeEmail.emailLabel')}
          description={t('workspace.profile.changeEmail.validityNote')}
          error={emailError}
        >
          <LabeledTextField
            type="email"
            placeholder={t('workspace.profile.changeEmail.emailPlaceholder')}
            value={newEmail}
            onChange={(e) => {
              setNewEmail(e.target.value);
              if (emailError) setEmailError(undefined);
            }}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !isLoading) handleValidateEmail();
            }}
            autoFocus
          />
        </FormField>
      )}
    </AppDialog>
  );
}
