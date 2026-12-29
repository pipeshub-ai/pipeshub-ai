'use client';

import React, { useState } from 'react';
import { TextField } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { PasswordRevealButton } from '@/app/components/ui/password-reveal-button';
import AuthField, { type AuthFieldProps } from './auth-field';

export const OTP_LENGTH = 6;

export type OtpFieldProps = Pick<AuthFieldProps, 'value' | 'onChange' | 'placeholder' | 'error' | 'autoFocus' | 'action'> & {
  id?: string;
  label?: string;
};

/** The emailed code: six digits, anything else is dropped. */
const OtpField = React.forwardRef<HTMLInputElement, OtpFieldProps>(function OtpField(
  { onChange, id = 'otp-field', label = 'OTP', placeholder = '******', ...rest },
  ref,
) {
  const { t } = useTranslation();
  const [visible, setVisible] = useState(false);

  return (
    <AuthField
      {...rest}
      ref={ref}
      id={id}
      label={label}
      placeholder={placeholder}
      type={visible ? 'text' : 'password'}
      inputMode="numeric"
      autoComplete="one-time-code"
      maxLength={OTP_LENGTH}
      style={{ letterSpacing: '0.2em', fontVariantNumeric: 'tabular-nums' }}
      onChange={(raw) => onChange(raw.replace(/\D/g, '').slice(0, OTP_LENGTH))}
    >
      <TextField.Slot side="right">
        <PasswordRevealButton
          shown={visible}
          onToggle={() => setVisible((v) => !v)}
          showLabel={t('auth.common.showOtp')}
          hideLabel={t('auth.common.hideOtp')}
        />
      </TextField.Slot>
    </AuthField>
  );
});

export default OtpField;
