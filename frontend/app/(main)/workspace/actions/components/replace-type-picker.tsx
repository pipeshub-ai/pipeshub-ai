'use client';

import React, { useEffect, useState } from 'react';
import { Flex, Select, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MAX_TOOLSETS_LIST_LIMIT, ToolsetsApi, type RegistryToolsetRow } from '@/app/(main)/toolsets/api';

/**
 * The org's stored actions cannot be read, so there is no card to open. After "Replace stored settings" the admin
 * chooses the action to set up again here; its setup form then opens with every secret required.
 */
export function ReplaceTypePicker({ onPick }: { onPick: (row: RegistryToolsetRow) => void }) {
  const { t } = useTranslation();
  const [rows, setRows] = useState<RegistryToolsetRow[]>([]);

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const res = await ToolsetsApi.getRegistryToolsets({
          page: 1,
          limit: MAX_TOOLSETS_LIST_LIMIT,
          includeTools: false,
          groupByCategory: false,
        });
        if (!cancelled) setRows(res.toolsets.filter((r) => (r.supportedAuthTypes ?? []).some((a) => a.toUpperCase() !== 'NONE')));
      } catch {
        if (!cancelled) setRows([]);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  return (
    <Flex direction="column" gap="2" align="start" data-testid="replace-type-picker">
      <Text size="2">{t('storedSettings.replacePickType')}</Text>
      <Select.Root
        onValueChange={(name) => {
          const row = rows.find((r) => r.name === name);
          if (row) onPick(row);
        }}
      >
        <Select.Trigger
          placeholder={t('storedSettings.replacePickTypePlaceholder')}
          aria-label={t('storedSettings.replacePickType')}
          data-testid="replace-type-trigger"
        />
        <Select.Content>
          {rows.map((r) => (
            <Select.Item key={r.name} value={r.name}>
              {r.displayName || r.name}
            </Select.Item>
          ))}
        </Select.Content>
      </Select.Root>
    </Flex>
  );
}
