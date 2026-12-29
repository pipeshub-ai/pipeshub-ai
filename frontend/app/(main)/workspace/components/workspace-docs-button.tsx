'use client';

import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';

/** The header button that opens a page's documentation in a new tab. */
export function WorkspaceDocsButton({ href, label }: { href: string; label?: string }) {
  const { t } = useTranslation();
  return (
    <Button intent="secondary" icon="open_in_new" onClick={() => window.open(href, '_blank', 'noopener,noreferrer')}>
      {label ?? t('common.docs')}
    </Button>
  );
}
