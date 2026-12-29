'use client';

import { useTranslation } from 'react-i18next';
import { Badge } from '@/app/components/ui/badge';

/** Marks a folder or collection that has nothing in it yet. */
export function EmptyBadge() {
  const { t } = useTranslation();
  return <Badge style={{ flexShrink: 0 }}>{t('kb.emptyFolder')}</Badge>;
}
