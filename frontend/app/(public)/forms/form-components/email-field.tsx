'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import AuthField, { type AuthFieldProps } from './auth-field';

export type EmailFieldProps = Omit<AuthFieldProps, 'id' | 'label' | 'type' | 'inputMode'> & { id?: string; label?: string };

/** The email of a sign-in or sign-up form. */
const EmailField = React.forwardRef<HTMLInputElement, EmailFieldProps>(function EmailField(
  { id = 'email-field', label, placeholder, ...rest },
  ref,
) {
  const { t } = useTranslation();
  return (
    <AuthField
      ref={ref}
      autoComplete="email"
      {...rest}
      id={id}
      type="text"
      inputMode="email"
      label={label ?? t('auth.common.emailLabel')}
      placeholder={placeholder ?? t('auth.common.emailPlaceholder')}
    />
  );
});

export default EmailField;
