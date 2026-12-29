'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Card } from '@/app/components/ui/card';
import { SwitchRow } from '../../../components/settings-row';

interface JitFieldProps {
  providerName: string;
  checked: boolean;
  onCheckedChange: (val: boolean) => void;
}

export function JitField({ providerName, checked, onCheckedChange }: JitFieldProps) {
  const { t } = useTranslation();
  return (
    <Card padding="sm">
      <SwitchRow
        label={t('workspace.authentication.jit.title')}
        description={t('workspace.authentication.jit.description', { providerName })}
        checked={checked}
        onChange={onCheckedChange}
      />
    </Card>
  );
}
