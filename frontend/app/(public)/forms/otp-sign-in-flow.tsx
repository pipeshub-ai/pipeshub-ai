'use client';

import React, { useRef, useState } from 'react';
import { Flex } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';
import { isValidEmail } from '@/lib/utils/validators';
import { EmailField, OtpField, OTP_LENGTH } from './form-components';
import type { AuthError } from '../hooks/use-auth-actions';

export interface OtpSignInFlowProps {
  email: string;
  onEmailChange: (email: string) => void;
  /** When true, email cannot be edited (a sign-in step before this one was passed with it). */
  lockEmail?: boolean;
  /** Reserved for parent flows; no back control in this component. */
  onBack?: () => void;
  sendLoginOtp: () => Promise<boolean>;
  signInWithOtp: (otp: string) => void | Promise<void>;
  otpSendLoading: boolean;
  otpVerifyLoading: boolean;
  error: AuthError | null;
  clearError: () => void;
}

/**
 * Single-screen email OTP sign-in: email + Send OTP, OTP field, Sign In.
 */
export default function OtpSignInFlow({
  email,
  onEmailChange,
  lockEmail = false,
  onBack: _onBack,
  sendLoginOtp,
  signInWithOtp,
  otpSendLoading,
  otpVerifyLoading,
  error,
  clearError,
}: OtpSignInFlowProps) {
  const { t } = useTranslation();
  const [otp, setOtp] = useState('');
  const [emailError, setEmailError] = useState('');
  const [otpValidationError, setOtpValidationError] = useState('');
  const emailRef = useRef<HTMLInputElement>(null);
  const otpRef = useRef<HTMLInputElement>(null);

  const trimmedEmail = email.trim();

  const ensureValidEmail = () => {
    if (!trimmedEmail) {
      setEmailError(t('auth.common.emailRequired'));
      emailRef.current?.focus();
      return false;
    }
    if (!isValidEmail(trimmedEmail)) {
      setEmailError(t('auth.common.emailInvalid'));
      emailRef.current?.focus();
      return false;
    }
    setEmailError('');
    return true;
  };

  const handleSendOtp = async () => {
    if (!ensureValidEmail() || otpSendLoading) return;
    clearError();
    await sendLoginOtp();
  };

  const handleSubmitOtp = async (e: React.FormEvent) => {
    e.preventDefault();
    if (otpVerifyLoading) return;
    setOtpValidationError('');
    if (!ensureValidEmail()) return;
    if (otp.length !== OTP_LENGTH) {
      setOtpValidationError(t('auth.common.otpInvalidLength'));
      otpRef.current?.focus();
      return;
    }
    clearError();
    await signInWithOtp(otp);
  };

  const otpInlineError =
    error?.type === 'generic' && error.message ? error.message : undefined;
  const otpFieldError = otpInlineError ?? otpValidationError;

  const emailLooksValid = !!trimmedEmail && isValidEmail(trimmedEmail);
  /** Send code only needs a valid email. */
  const canSendOtp = emailLooksValid && !otpSendLoading;

  return (
    <form onSubmit={handleSubmitOtp}>
      <Flex direction="column" gap="4">
        <EmailField
          ref={emailRef}
          value={email}
          onChange={(v) => {
            onEmailChange(v);
            setEmailError('');
            clearError();
          }}
          error={emailError}
          readOnly={lockEmail}
          autoFocus={!lockEmail}
        />

        <OtpField
          ref={otpRef}
          value={otp}
          onChange={(v) => {
            setOtp(v);
            setOtpValidationError('');
            clearError();
          }}
          error={otpFieldError}
          autoFocus={lockEmail}
          action={
            <Button
              type="button"
              intent="link"
              size="sm"
              disabled={!canSendOtp}
              loading={otpSendLoading}
              loadingLabel={t('auth.common.sending')}
              onClick={() => void handleSendOtp()}
              style={{ flexShrink: 0, marginInlineEnd: -8 }}
            >
              {t('auth.common.sendOtp')}
            </Button>
          }
        />

        <Button
          size="lg"
          type="submit"
          loading={otpVerifyLoading}
          loadingLabel={t('auth.common.signingIn')}
          style={{ width: '100%' }}
        >
          {t('auth.common.signIn')}
        </Button>
      </Flex>
    </form>
  );
}
