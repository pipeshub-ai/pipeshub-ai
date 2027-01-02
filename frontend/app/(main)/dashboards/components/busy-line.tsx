'use client';

import { Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';

/** Why numbers are not there yet, or could not be read: one person can have only so many counted in a minute. */
export function BusyLine() {
  const { t } = useTranslation();
  return <Text as="p" role="status" size="2" style={{ margin: 0, color: 'var(--text-primary)' }}>{t('dashboards.page.busy')}</Text>;
}
