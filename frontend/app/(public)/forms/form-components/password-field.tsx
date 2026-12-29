'use client';

import React, { useState } from 'react';
import { TextField } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { Button } from '@/app/components/ui/button';
import { PasswordRevealButton } from '@/app/components/ui/password-reveal-button';
import AuthField, { type AuthFieldProps } from './auth-field';

export interface PasswordFieldProps extends Omit<AuthFieldProps, 'id' | 'label' | 'type' | 'action' | 'children'> {
  id?: string;
  label?: string;
  showForgotPassword?: boolean;
  onForgotPassword?: () => void;
  forgotLoading?: boolean;
}

/** A password with its reveal button and, on a sign-in form, "Forgot password". */
const PasswordField = React.forwardRef<HTMLInputElement, PasswordFieldProps>(function PasswordField(
  {
    id = 'password-field',
    label,
    placeholder,
    showForgotPassword = false,
    onForgotPassword,
    forgotLoading = false,
    ...rest
  },
  ref,
) {
  const { t } = useTranslation();
  const [visible, setVisible] = useState(false);

  return (
    <AuthField
      ref={ref}
      autoComplete="current-password"
      required
      {...rest}
      id={id}
      label={label ?? t('auth.common.passwordLabel')}
      placeholder={placeholder ?? t('auth.common.passwordPlaceholder')}
      type={visible ? 'text' : 'password'}
      action={
        showForgotPassword &&
        onForgotPassword && (
          <Button
            type="button"
            intent="link"
            size="sm"
            loading={forgotLoading}
            loadingLabel={t('auth.common.sending')}
            onClick={onForgotPassword}
            style={{ flexShrink: 0, marginInlineEnd: -8 }}
          >
            {t('auth.common.forgotPassword')}
          </Button>
        )
      }
    >
      <TextField.Slot side="right">
        <PasswordRevealButton shown={visible} onToggle={() => setVisible((v) => !v)} />
      </TextField.Slot>
    </AuthField>
  );
});

export default PasswordField;
