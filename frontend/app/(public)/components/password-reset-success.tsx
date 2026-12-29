'use client';

import React from 'react';
import { useRouter } from 'next/navigation';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';
import { useBrand } from '@/lib/branding';
import AuthTitleSection from './auth-title-section';

/** The new password is saved: sends the person to sign in with it. */
export default function PasswordResetSuccess({ joining = false }: { joining?: boolean }) {
  const { t } = useTranslation();
  const router = useRouter();
  const brand = useBrand();

  return (
    <div className="enter">
      <AuthTitleSection
        title={joining ? t('resetPassword.join.doneTitle') : 'Your password has been changed!'}
        subtitle={
          joining
            ? t('resetPassword.join.doneBody')
            : `Your password has been successfully updated. You can now sign in to your ${brand.productName} workspace with your new password.`
        }
      />
      <Button size="lg" style={{ width: '100%' }} onClick={() => router.push('/login')}>
        {t('auth.common.signIn')}
      </Button>
    </div>
  );
}
