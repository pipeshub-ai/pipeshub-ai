'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Badge } from '@/app/components/ui/badge';
import type { Tone } from '@/app/components/ui/design-config';

export type UserStatus = 'Active' | 'Inactive' | 'Pending' | 'Expired' | 'Deactivated' | 'Blocked';

const STATUS_TONE: Record<UserStatus, Tone> = {
  Active: 'success',
  Inactive: 'neutral',
  Pending: 'warning',
  Expired: 'danger',
  Deactivated: 'neutral',
  Blocked: 'danger',
};

export interface StatusBadgeProps {
  status: UserStatus;
}

/** A person's standing in the workspace, for the people tables. */
export function StatusBadge({ status }: StatusBadgeProps) {
  const { t } = useTranslation();
  return <Badge tone={STATUS_TONE[status] ?? 'neutral'}>{t(`workspace.users.statuses.${status.toLowerCase()}`)}</Badge>;
}
