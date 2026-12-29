'use client';

import Link from 'next/link';
import { StatusPage } from '@/app/components/feedback/status-page';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';

/** Shown by a provider's callback page that has no sign-in window to answer to. */
export default function SignInNotCompleted() {
  const { t } = useTranslation();

  return (
    <StatusPage
      icon="info"
      title={t('auth.login.notCompletedTitle')}
      action={
        <Button asChild>
          <Link href="/login">{t('resetPassword.failure.backToSignIn')}</Link>
        </Button>
      }
    >
      {t('auth.login.notCompletedDescription')}
    </StatusPage>
  );
}
