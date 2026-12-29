'use client';

import React from 'react';
import { DropdownMenu } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { IconButton } from '@/app/components/ui/icon-button';
import { IconMenuItem } from '@/app/components/ui/icon-menu-item';

export interface HeaderOverflowItem {
  label: string;
  icon: string;
  onSelect: () => void;
}

/** Collapses secondary header actions into one menu on phones. */
export function HeaderOverflowMenu({ items }: { items: HeaderOverflowItem[] }) {
  const { t } = useTranslation();
  return (
    <DropdownMenu.Root>
      <DropdownMenu.Trigger>
        <IconButton type="button" size="md" intent="secondary" icon="more_horiz" aria-label={t('common.moreOptions')} />
      </DropdownMenu.Trigger>
      <DropdownMenu.Content align="end">
        {items.map((item) => (
          <IconMenuItem key={item.label} icon={item.icon} onSelect={item.onSelect}>
            {item.label}
          </IconMenuItem>
        ))}
      </DropdownMenu.Content>
    </DropdownMenu.Root>
  );
}
