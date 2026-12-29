'use client';

import React from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { Fold } from '@/app/components/ui/fold';

/** Server limits (`modules/projects/constants/constants.ts`); the inputs stop at them so a save never fails on length. */
export const PROJECT_NAME_MAX = 100;
export const PROJECT_DESCRIPTION_MAX = 1000;
export const PROJECT_INSTRUCTIONS_MAX = 8000;

/** "120 / 1000", turning amber in the last 10% so the limit isn't a surprise. */
export function CharCount({ id, length, max }: { id?: string; length: number; max: number }) {
  const { t } = useTranslation();
  const nearLimit = length >= max * 0.9;
  return (
    <Text
      id={id}
      size="1"
      aria-live={nearLimit ? 'polite' : undefined}
      style={{ color: nearLimit ? 'var(--amber-11)' : 'var(--text-secondary)', flexShrink: 0, fontVariantNumeric: 'tabular-nums' }}
    >
      {t('chat.projects.charCount', { length, max })}
    </Text>
  );
}

interface LabeledFieldProps {
  id: string;
  label: string;
  /** Folds open under the input, so the dialog grows smoothly instead of jumping or keeping an empty row. */
  error?: string | null;
  errorId?: string;
  counter?: React.ReactNode;
  children: React.ReactNode;
}

export function LabeledField({ id, label, error, errorId, counter, children }: LabeledFieldProps) {
  return (
    <Flex direction="column" gap="1">
      <Flex align="end" justify="between" gap="2">
        <Text as="label" htmlFor={id} size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
          {label}
        </Text>
        {counter}
      </Flex>
      {children}
      <Fold open={Boolean(error)}>
        <Text as="p" id={errorId} size="1" role="alert" style={{ color: 'var(--red-11)' }}>
          {error}
        </Text>
      </Fold>
    </Flex>
  );
}
