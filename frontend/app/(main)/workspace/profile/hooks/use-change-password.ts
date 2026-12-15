'use client';

import { useState, useCallback } from 'react';
import { useTranslation } from 'react-i18next';
import { ProfileApi } from '../api';
import { describeFailure, isUntoldFailure } from '@/lib/api/error-description';
import { validatePassword } from '@/lib/utils/validators';

// ========================================
// Types
// ========================================

export interface FormState {
  currentPassword: string;
  newPassword: string;
  confirmPassword: string;
}

export interface FormErrors {
  currentPassword?: string;
  newPassword?: string;
  confirmPassword?: string;
}

export type DialogView = 'form' | 'error';

export interface UseChangePasswordOptions {
  onOpenChange: (open: boolean) => void;
  onSuccess: () => void;
}

// ========================================
// Hook
// ========================================

export function useChangePassword({ onOpenChange, onSuccess }: UseChangePasswordOptions) {
  const { t } = useTranslation();
  const [view, setView] = useState<DialogView>('form');
  const [form, setForm] = useState<FormState>({
    currentPassword: '',
    newPassword: '',
    confirmPassword: '',
  });
  const [errors, setErrors] = useState<FormErrors>({});
  const [showNewPassword, setShowNewPassword] = useState(false);
  const [showConfirmPassword, setShowConfirmPassword] = useState(false);
  const [isLoading, setIsLoading] = useState(false);
  const [apiErrorMessage, setApiErrorMessage] = useState<string>('');

  const resetForm = useCallback(() => {
    setForm({ currentPassword: '', newPassword: '', confirmPassword: '' });
    setErrors({});
    setShowNewPassword(false);
    setShowConfirmPassword(false);
    setView('form');
    setApiErrorMessage('');
  }, []);

  const handleClose = useCallback(() => {
    if (isLoading) return;
    resetForm();
    onOpenChange(false);
  }, [isLoading, resetForm, onOpenChange]);

  const handleOpenChange = useCallback(
    (next: boolean) => {
      if (!next) {
        if (isLoading) return;
        resetForm();
      }
      onOpenChange(next);
    },
    [isLoading, resetForm, onOpenChange]
  );

  const validate = useCallback((): boolean => {
    const newErrors: FormErrors = {};

    if (!form.currentPassword) {
      newErrors.currentPassword = t('workspace.profile.changePassword.currentRequired');
    }

    if (!form.newPassword) {
      newErrors.newPassword = t('workspace.profile.changePassword.newRequired');
    } else {
      const pwError = validatePassword(form.newPassword);
      if (pwError) newErrors.newPassword = t(`validation.password.${pwError}`);
    }

    if (!form.confirmPassword) {
      newErrors.confirmPassword = t('workspace.profile.changePassword.confirmRequired');
    } else if (form.confirmPassword !== form.newPassword) {
      newErrors.confirmPassword = t('validation.password.mismatch');
    }

    setErrors(newErrors);
    return Object.keys(newErrors).length === 0;
  }, [form, t]);

  const handleSave = useCallback(async () => {
    if (!validate()) return;

    setIsLoading(true);
    try {
      await ProfileApi.changePassword({
        currentPassword: form.currentPassword,
        newPassword: form.newPassword,
      });
      resetForm();
      onOpenChange(false);
      onSuccess();
    } catch (err: unknown) {
      if (isUntoldFailure(err)) return;
      // `apiClient` rejects with a ProcessedError (the server's words in `message`), not an axios error.
      setApiErrorMessage(
        describeFailure(err, t('workspace.profile.changePassword.defaultError'))
      );
      setView('error');
    } finally {
      setIsLoading(false);
    }
  }, [form, validate, resetForm, onOpenChange, onSuccess, t]);

  const handleTryAgain = useCallback(() => {
    setView('form');
    setErrors({});
  }, []);

  return {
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
  };
}
