'use client';

import { StatusPage } from '@/app/components/feedback/status-page';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';

/**
 * Shown once an OAuth result has been handed to the PipesHub desktop app.
 *
 * The automatic navigation to the `pipeshub://` link is best effort: browsers
 * prompt before handing a custom scheme to an application, and some suppress
 * the navigation entirely when it is not driven by a user gesture. The link
 * here is the guaranteed path, so it is never hidden behind a delay.
 */
export default function DesktopHandoffNotice({
  deepLink,
  titleKey = 'auth.desktopHandoff.title',
}: {
  deepLink: string;
  /** i18n key for the heading; sign-in by default, integration callbacks pass their own. */
  titleKey?: string;
}) {
  const { t } = useTranslation();

  return (
    <StatusPage
      icon="desktop_windows"
      title={t(titleKey)}
      action={
        <Button asChild>
          <a href={deepLink}>{t('auth.desktopHandoff.openApp')}</a>
        </Button>
      }
    >
      {t('auth.desktopHandoff.description')}
    </StatusPage>
  );
}
