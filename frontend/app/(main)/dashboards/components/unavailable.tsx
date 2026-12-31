'use client';

import { Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { selectIsAdmin, useUserStore } from '@/lib/store/user-store';
import { Page } from './page-header';
import { PageMessage } from './page-message';

/** The workspace cannot serve dashboards. An administrator reads what is missing; nobody else can do anything about it. */
export function Unavailable({ reasons }: { reasons: string[] }) {
  const { t } = useTranslation();
  const isAdmin = useUserStore(selectIsAdmin);
  const missing = [
    ...(reasons.includes('switched_off') ? [t('dashboards.unavailable.switchedOff')] : []),
    ...(reasons.includes('store_cannot_answer') ? [t('dashboards.unavailable.store')] : []),
  ];
  return (
    <Page>
      <PageMessage
        icon="monitoring"
        title={t('dashboards.unavailable.title')}
        description={isAdmin && missing.length > 0 ? (
          <>
            <Text as="p" size="2" style={{ margin: 0 }}>{t('dashboards.unavailable.missing')}</Text>
            <ul style={{ margin: 0, padding: 0, listStyle: 'none' }}>{missing.map((line) => <li key={line}>{line}</li>)}</ul>
          </>
        ) : undefined}
      />
    </Page>
  );
}
