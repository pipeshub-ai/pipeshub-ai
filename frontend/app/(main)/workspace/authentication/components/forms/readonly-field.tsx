'use client';

import React from 'react';
import { Flex, Text, TextField } from '@radix-ui/themes';
import { Notice } from '@/app/components/ui/notice';
import { FieldLabel } from './field-label';
import type { ReadonlyFieldDef } from '../../constants';

interface ReadonlyFieldProps {
  field: ReadonlyFieldDef;
  value: string;
  warned: boolean;
}

export function ReadonlyField({ field, value, warned }: ReadonlyFieldProps) {
  return (
    <Flex direction="column" gap="1">
      <FieldLabel label={field.label} labelSuffix={field.labelSuffix} />
      <TextField.Root
        value={value}
        readOnly
        style={{ backgroundColor: 'var(--fill-muted)', cursor: 'default' }}
      />
      {field.helperText && (
        <Text size="1" style={{ color: 'var(--text-secondary)' }}>
          {field.helperText}
        </Text>
      )}
      {warned && field.warningText && (
        <Notice tone="warning">{field.warningText}</Notice>
      )}
    </Flex>
  );
}
