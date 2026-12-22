'use client';

import React, { useRef, useState } from 'react';
import { Box, Flex } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { LoadingButton } from '@/app/components/ui/loading-button';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { validatePassword } from '@/lib/utils/validators';
import type { JwtUser } from '@/lib/utils/auth-helpers';
import AuthTitleSection from '../components/auth-title-section';
import UserBadge from '../components/user-badge';
import { PasswordField, ErrorBanner } from './form-components';
import { AuthApi } from '../api';
import { toast } from '@/lib/store/toast-store';
import { apiErrorStatus } from '@/lib/api/caught-api-error';
import {
  formatBlockedUntil,
  getUserAccountApiErrorMessage,
  getUserAccountApiResponseMessage,
  getUserAccountBlockedUntil,
} from '@/lib/api/user-account-api-error';

// ─── Props ────────────────────────────────────────────────────────────────────

export interface ChangePasswordProps {
  /** The JWT reset token from the email link. */
  token: string;
  /** Decoded user info (for the top-right badge). */
  user?: JwtUser;
  /** Called after a successful password change. */
  onSuccess: () => void;
  /**
   * Called when the backend rejects the token because the user no longer
   * exists (e.g. the invite was cancelled or the account was deleted).
   * The parent should swap to the invite-expired / reset-expired failure screen.
   */
  onInvalidToken?: () => void;
  /** Disable all inputs (e.g. when token is missing/invalid). */
  disabled?: boolean;
  /** The link is an invite: the person is choosing their first password, not changing one. */
  joining?: boolean;
}

// ─── Component ────────────────────────────────────────────────────────────────

/**
 * ChangePassword — reset-password form.
 *
 * Composes: AuthTitleSection("Change Password") + UserBadge +
 * two PasswordField instances + ErrorBanner + Save button.
 *
 * Matches Figma node 5005-5571.
 */
export default function ChangePassword({
  token,
  user,
  onSuccess,
  onInvalidToken,
  disabled = false,
  joining = false,
}: ChangePasswordProps) {
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  const [newPassword, setNewPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');
  const [loading, setLoading] = useState(false);
  const [newPwError, setNewPwError] = useState('');
  const [confirmError, setConfirmError] = useState('');
  const [serverError, setServerError] = useState('');
  const confirmRef = useRef<HTMLInputElement>(null);

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault();
    setNewPwError('');
    setConfirmError('');
    setServerError('');

    const pwError = validatePassword(newPassword);
    if (pwError) {
      setNewPwError(t(`validation.password.${pwError}`));
      return;
    }
    if (newPassword !== confirmPassword) {
      setConfirmError(t('validation.password.mismatch'));
      return;
    }

    setLoading(true);
    try {
      await AuthApi.resetPasswordViaEmailLink(token, newPassword);
      onSuccess();
    } catch (error: unknown) {
      const status = apiErrorStatus(error);
      const serverMsg = getUserAccountApiErrorMessage(error, '');
      const blockedUntil = getUserAccountBlockedUntil(error);
      const lower = serverMsg.toLowerCase();

      // The `[blockedUntil:...]` marker is the server's signal; the English check is the fallback without one.
      if (blockedUntil || lower.includes('blocked') || lower.includes('multiple incorrect')) {
        const until = formatBlockedUntil(blockedUntil);
        toast.error(getUserAccountApiResponseMessage(error) || t('auth.common.accountDisabled'), {
          description: until
            ? t('auth.toasts.tryAgainAfter', { time: until })
            : t('auth.common.tooManyIncorrectCredentials'),
          duration: null,
        });
      } else if (status === 400) {
        // Business logic error (e.g. "Old and new password cannot be same") —
        // show it inline in the form; this is NOT a token problem.
        setServerError(serverMsg || t('resetPassword.failure.genericLinkInvalidMessage'));
      } else if (status === undefined || status >= 500) {
        // The server or the network failed, not the link: nothing was changed and
        // the same link can be submitted again.
        setServerError(serverMsg || t('common.errorOccurred'));
      } else if (onInvalidToken) {
        // 401, 404, or other 4xx errors mean the token is truly invalid or
        // expired (cancelled invite, deleted account, stale token). Lift to the
        // parent for the invite-expired / reset-expired failure screen.
        onInvalidToken();
      } else {
        setServerError(serverMsg || t('resetPassword.failure.genericLinkInvalidMessage'));
      }
    } finally {
      setLoading(false);
    }
  };

  return (
    <Box style={{ width: '100%', maxWidth: '440px', position: 'relative' }}>
      {/* ── User badge (top-right) ─────────────────────────────── */}
      {user && (user.email || user.name) && (
        <Box
          style={
            isMobile
              ? { marginBottom: 'var(--space-4)', maxWidth: '100%' }
              : { position: 'absolute', top: '-8px', right: 0 }
          }
        >
          <UserBadge user={user} />
        </Box>
      )}

      <AuthTitleSection
        title={joining ? t('resetPassword.join.title') : t('resetPassword.form.title')}
        subtitle={joining ? t('resetPassword.join.subtitle') : ''}
      />

      {/* ── Form ─────────────────────────────────────────────── */}
      <form onSubmit={handleSave}>
        <Flex direction="column" gap="4">
          <PasswordField
            value={newPassword}
            onChange={(v) => {
              setNewPassword(v);
              setNewPwError('');
            }}
            onKeyDown={(e) => {
              if (e.key === 'Enter') {
                e.preventDefault();
                const err = validatePassword(newPassword);
                if (err) {
                  setNewPwError(t(`validation.password.${err}`));
                  return;
                }
                setNewPwError('');
                confirmRef.current?.focus();
              }
            }}
            onBlur={() => {
              if (newPassword) {
                const err = validatePassword(newPassword);
                if (err) setNewPwError(t(`validation.password.${err}`));
              }
            }}
            label={t('resetPassword.form.newPasswordLabel')}
            placeholder={t('resetPassword.form.newPasswordPlaceholder')}
            error={newPwError}
            hint={newPwError ? undefined : t('validation.password.rules')}
            autoComplete="new-password"
            autoFocus
            disabled={disabled}
            id="new-password"
          />

          <PasswordField
            ref={confirmRef}
            value={confirmPassword}
            onChange={(v) => {
              setConfirmPassword(v);
              setConfirmError('');
            }}
            onBlur={() => {
              if (confirmPassword && confirmPassword !== newPassword) {
                setConfirmError(t('validation.password.mismatch'));
              }
            }}
            label={t('resetPassword.form.confirmPasswordLabel')}
            placeholder={t('resetPassword.form.confirmPasswordPlaceholder')}
            error={confirmError}
            autoComplete="new-password"
            disabled={disabled}
            id="confirm-password"
          />

          {serverError && <ErrorBanner message={serverError} />}

          <LoadingButton
            type="submit"
            size="3"
            disabled={disabled || !newPassword || !confirmPassword}
            loading={loading}
            loadingLabel={t('action.saving')}
            style={{
              width: '100%',
              backgroundColor:
                !disabled && newPassword && confirmPassword
                  ? 'var(--accent-9)'
                  : undefined,
              color:
                !disabled && newPassword && confirmPassword ? 'white' : undefined,
              fontWeight: 500,
            }}
          >
            {t('action.save')}
          </LoadingButton>
        </Flex>
      </form>
    </Box>
  );
}
