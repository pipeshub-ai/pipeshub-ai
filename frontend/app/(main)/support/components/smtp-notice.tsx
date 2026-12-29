'use client';

import { useTranslation } from 'react-i18next';
import { Notice } from '@/app/components/ui/notice';

/** Shown on the support and feedback forms when the workspace has no SMTP: the message goes out from the person's own email app. */
export function SmtpNotice({ supportEmail, isAdmin }: { supportEmail: string; isAdmin: boolean }) {
  const { t } = useTranslation();
  return (
    <Notice tone="warning" icon="mail_lock" title={t('support.details.smtpTitle')}>
      {t('support.details.smtpBody', { email: supportEmail })}{' '}
      {isAdmin ? t('support.details.smtpAdmin') : t('support.details.smtpMember')}
    </Notice>
  );
}
