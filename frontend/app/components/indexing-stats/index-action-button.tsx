'use client';

import React from 'react';
import { Button } from '@/app/components/ui/button';
import { PermissionLockIcon } from '@/config';

export interface IndexActionButtonProps {
  label: string;
  /** Fuller name for screen readers; it should start with the visible label. */
  ariaLabel?: string;
  icon: string;
  /** `orange` marks the action that clears failures. Default: `gray`. */
  color?: 'orange' | 'gray';
  /** @deprecated Has no effect: the kit button colours its own icon. */
  iconColor?: string;
  onClick?: () => void;
  disabled?: boolean;
  loading?: boolean;
  /** The caller's group permissions do not allow this action: disabled, with a lock. */
  locked?: boolean;
}

/** An action on a connector's or collection's records: sync, stop, refresh, reindex, retry. */
export function IndexActionButton({ label, ariaLabel, icon, color = 'gray', onClick, disabled, loading, locked = false }: IndexActionButtonProps) {
  return (
    <Button
      type="button"
      size="sm"
      intent={color === 'orange' ? 'accent' : 'secondary'}
      icon={icon}
      aria-label={ariaLabel}
      onClick={onClick}
      disabled={disabled || locked}
      loading={loading}
    >
      {label}
      {locked && <PermissionLockIcon />}
    </Button>
  );
}
