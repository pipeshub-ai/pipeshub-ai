'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Badge } from '@radix-ui/themes';
import type { BadgeProps } from '@radix-ui/themes';

export type UserStatus = 'Active' | 'Inactive' | 'Pending' | 'Expired' | 'Deactivated' | 'Blocked';

/**
 * Map status to Radix Badge color.
 *
 * | Status       | Color   |
 * |-------------|---------|
 * | Active       | jade    |
 * | Inactive     | gray    |
 * | Pending      | amber   |
 * | Expired      | red     |
 * | Deactivated  | gray    |
 * | Blocked      | red     |
 */
const STATUS_COLOR_MAP: Record<UserStatus, BadgeProps['color']> = {
  Active: 'jade',
  Inactive: 'gray',
  Pending: 'amber',
  Expired: 'red',
  Deactivated: 'gray',
  Blocked: 'red',
};

export interface StatusBadgeProps {
  /** User status value */
  status: UserStatus;
}

/**
 * StatusBadge — color-coded status badge for the Users table.
 */
export function StatusBadge({ status }: StatusBadgeProps) {
  const { t } = useTranslation();
  return (
    <Badge variant="soft" color={STATUS_COLOR_MAP[status] ?? 'gray'} size="1">
      {t(`workspace.users.statuses.${status.toLowerCase()}`)}
    </Badge>
  );
}
