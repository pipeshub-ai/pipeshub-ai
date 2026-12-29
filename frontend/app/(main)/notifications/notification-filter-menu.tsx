'use client';

import { useMemo, useState } from 'react';
import { DropdownMenu, Flex, Text, Tooltip, Box } from '@radix-ui/themes';
import { IconButton } from '@/app/components/ui/icon-button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { useTranslation } from 'react-i18next';
import type { NotificationListFilter } from './api';

/** Raised above the notifications panel when portaled to document.body. */
export const NOTIFICATIONS_PANEL_TOOLTIP_CLASS = 'ph-notifications-panel-tooltip';

export function useNotificationFilterLabels(): Record<NotificationListFilter, string> {
  const { t } = useTranslation();
  return useMemo(
    () => ({
      all: t('notifications.filterAll'),
      unread: t('notifications.filterOnlyUnread'),
      archived: t('notifications.filterArchived'),
    }),
    [t],
  );
}

interface NotificationFilterMenuProps {
  value: NotificationListFilter;
  onChange: (filter: NotificationListFilter) => void;
}

const FILTER_OPTIONS: { id: NotificationListFilter; icon: string }[] = [
  { id: 'all', icon: 'all_inbox' },
  { id: 'unread', icon: 'mark_email_unread' },
  { id: 'archived', icon: 'archive' },
];

/**
 * Filter icon + dropdown (All / Unread / Archived), matching inbox filter popover layout.
 */
export function NotificationFilterMenu({ value, onChange }: NotificationFilterMenuProps) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const labels = useNotificationFilterLabels();

  const filterTooltip = t('notifications.filterTooltip', {
    filter: labels[value],
  });

  return (
    <Box style={{ display: 'inline-flex', flexShrink: 0, position: 'relative' }}>
      <DropdownMenu.Root open={open} onOpenChange={setOpen} modal={false}>
        <Tooltip
          className={NOTIFICATIONS_PANEL_TOOLTIP_CLASS}
          content={filterTooltip}
          side="bottom"
        >
          <DropdownMenu.Trigger>
            <IconButton
              className="touch-size"
              aria-label={t('notifications.filter')}
              icon="filter_list"
              onClick={(e) => e.stopPropagation()}
            />
          </DropdownMenu.Trigger>
        </Tooltip>
        <DropdownMenu.Content
        data-ph-notifications-filter-menu=""
        side="bottom"
        align="end"
        sideOffset={4}
        onClick={(e) => e.stopPropagation()}
        onPointerDown={(e) => e.stopPropagation()}
        style={{
          minWidth: 200,
          padding: 'var(--space-1)',
          zIndex: 'calc(var(--z-overlay) + 1)',
        }}
      >
        {FILTER_OPTIONS.map((option) => {
          const selected = value === option.id;
          return (
            <DropdownMenu.Item
              key={option.id}
              onSelect={(e) => {
                e.preventDefault();
                onChange(option.id);
                setOpen(false);
              }}
            >
              <Flex align="center" justify="between" gap="3" style={{ width: '100%' }}>
                <Flex align="center" gap="2">
                  <MaterialIcon name={option.icon} size={18} color="var(--text-secondary)" />
                  <Text size="2" style={{ color: 'var(--text-primary)' }}>
                    {labels[option.id]}
                  </Text>
                </Flex>
                {selected && (
                  <MaterialIcon name="check" size={18} color="var(--text-primary)" />
                )}
              </Flex>
            </DropdownMenu.Item>
          );
        })}
        </DropdownMenu.Content>
      </DropdownMenu.Root>
    </Box>
  );
}
