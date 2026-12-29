'use client';

import React from 'react';
import { useRouter } from 'next/navigation';
import { useTranslation } from 'react-i18next';
import { Flex } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { Notice } from '@/app/components/ui/notice';
import {
  PASSWORD_RESET_FAILURE_VARIANT,
  PASSWORD_RESET_FAILURE_MESSAGE_KEYS,
} from '../reset-password/constants';
import type { PasswordResetFailureProps } from '../reset-password/types';
import AuthTitleSection from './auth-title-section';

/** No token in the address, or one that has expired (invite or reset): says why, and leads back to sign-in. */
export default function PasswordResetFailure({
  variant = PASSWORD_RESET_FAILURE_VARIANT.MISSING_TOKEN,
}: PasswordResetFailureProps) {
  const router = useRouter();
  const { t } = useTranslation();

  return (
    <div className="enter">
      <AuthTitleSection subtitle="" />
      <Flex direction="column" gap="4">
        <Notice tone="danger" role="alert">
          {t(PASSWORD_RESET_FAILURE_MESSAGE_KEYS[variant])}
        </Notice>
        <Button size="lg" style={{ width: '100%' }} onClick={() => router.push('/login')}>
          {t('resetPassword.failure.backToSignIn')}
        </Button>
      </Flex>
    </div>
  );
}
