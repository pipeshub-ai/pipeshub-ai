'use client';

import { PasswordRevealButton } from '@/app/components/ui/password-reveal-button';
import React from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, TextField } from '@radix-ui/themes';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Button } from '@/app/components/ui/button';
import { Notice } from '@/app/components/ui/notice';
import { FormField, LabeledTextField } from '../../components/form-field';
import { useChangePassword } from '../hooks/use-change-password';
import { validatePassword } from '@/lib/utils/validators';

// ========================================
// Types
// ========================================

export interface ChangePasswordDialogProps {
  /** Controls open/close */
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Called after a successful password change (before dialog closes) */
  onSuccess: () => void;
}

// ========================================
// Component
// ========================================

/**
 * ChangePasswordDialog — inline modal for changing the user's account password.
 *
 * Views:
 *  - "form"  — three password fields with validation
 *  - "error" — API error state with Try Again / Cancel actions
 */
export function ChangePasswordDialog({
  open,
  onOpenChange,
  onSuccess,
}: ChangePasswordDialogProps) {
  const {
    view,
    form,
    errors,
    showNewPassword,
    showConfirmPassword,
    isLoading,
    apiErrorMessage,
    setForm,
    setErrors,
    setShowNewPassword,
    setShowConfirmPassword,
    handleClose,
    handleOpenChange,
    handleSave,
    handleTryAgain,
  } = useChangePassword({ onOpenChange, onSuccess });

  const { t } = useTranslation();
  const isFormValid =
    form.currentPassword.trim() !== '' &&
    form.newPassword.trim() !== '' &&
    form.confirmPassword.trim() !== '' &&
    validatePassword(form.newPassword) === null &&
    form.confirmPassword === form.newPassword;

  const failed = view !== 'form';

  return (
    <AppDialog
      open={open}
      onOpenChange={handleOpenChange}
      title={t('workspace.profile.changePassword.title')}
      footer={
        <>
          <Button intent="secondary" type="button" onClick={handleClose} disabled={isLoading}>
            {t('action.cancel')}
          </Button>
          {failed ? (
            <Button type="button" onClick={handleTryAgain}>
              {t('message.tryAgain')}
            </Button>
          ) : (
            <Button
              type="button"
              onClick={handleSave}
              disabled={!isFormValid}
              loading={isLoading}
              loadingLabel={t('action.saving')}
            >
              {t('action.save')}
            </Button>
          )}
        </>
      }
    >
      {failed ? (
        <Notice tone="danger" role="alert" title={t('workspace.profile.changePassword.updateError')}>
          {apiErrorMessage}
        </Notice>
      ) : (
        <Flex direction="column" gap="4">
          <FormField label={t('workspace.profile.changePassword.currentPassword')} error={errors.currentPassword}>
            <LabeledTextField
              type="password"
              autoComplete="current-password"
              placeholder={t('workspace.profile.changePassword.currentPasswordPlaceholder')}
              value={form.currentPassword}
              onChange={(e) => {
                const value = e.target.value;
                setForm((f) => ({ ...f, currentPassword: value }));
                if (errors.currentPassword)
                  setErrors((prev) => ({ ...prev, currentPassword: undefined }));
              }}
            />
          </FormField>

          <FormField
            label={t('workspace.profile.changePassword.newPassword')}
            description={t('validation.password.rules')}
            error={errors.newPassword}
          >
            <LabeledTextField
              type={showNewPassword ? 'text' : 'password'}
              autoComplete="new-password"
              placeholder={t('workspace.profile.changePassword.newPasswordPlaceholder')}
              value={form.newPassword}
              onChange={(e) => {
                const value = e.target.value;
                setForm((f) => ({ ...f, newPassword: value }));
                // Inline strength validation
                const pwError = value ? validatePassword(value) : null;
                setErrors((prev) => ({ ...prev, newPassword: pwError ? t(`validation.password.${pwError}`) : undefined }));
                // Re-check confirm match if already filled
                if (form.confirmPassword) {
                  setErrors((prev) => ({
                    ...prev,
                    confirmPassword:
                      form.confirmPassword !== value
                        ? t('validation.password.mismatch')
                        : undefined,
                  }));
                }
              }}
            >
              <TextField.Slot side="right">
                <PasswordRevealButton shown={showNewPassword} onToggle={() => setShowNewPassword((v) => !v)} />
              </TextField.Slot>
            </LabeledTextField>
          </FormField>

          <FormField label={t('workspace.profile.changePassword.confirmPassword')} error={errors.confirmPassword}>
            <LabeledTextField
              type={showConfirmPassword ? 'text' : 'password'}
              autoComplete="new-password"
              placeholder={t('workspace.profile.changePassword.confirmPasswordPlaceholder')}
              value={form.confirmPassword}
              onChange={(e) => {
                const value = e.target.value;
                setForm((f) => ({ ...f, confirmPassword: value }));
                // Inline match validation
                if (value && value !== form.newPassword) {
                  setErrors((prev) => ({
                    ...prev,
                    confirmPassword: t('validation.password.mismatch'),
                  }));
                } else {
                  setErrors((prev) => ({ ...prev, confirmPassword: undefined }));
                }
              }}
            >
              <TextField.Slot side="right">
                <PasswordRevealButton shown={showConfirmPassword} onToggle={() => setShowConfirmPassword((v) => !v)} />
              </TextField.Slot>
            </LabeledTextField>
          </FormField>
        </Flex>
      )}
    </AppDialog>
  );
}
