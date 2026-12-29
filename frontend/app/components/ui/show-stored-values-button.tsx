'use client';

import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';

interface ShowStoredValuesButtonProps {
  loading?: boolean;
  disabled?: boolean;
  onClick: () => void;
}

/** The settings-form control that refetches a config with its stored secrets filled in. */
export function ShowStoredValuesButton({ loading, disabled, onClick }: ShowStoredValuesButtonProps) {
  const { t } = useTranslation();
  const isMobile = useIsMobile();

  return (
    <Button
      intent="quiet"
      size="sm"
      type="button"
      icon="visibility"
      loading={loading}
      disabled={disabled}
      style={isMobile ? { minWidth: 44, minHeight: 44 } : undefined}
      onClick={onClick}
    >
      {t('form.showStoredValues')}
    </Button>
  );
}
