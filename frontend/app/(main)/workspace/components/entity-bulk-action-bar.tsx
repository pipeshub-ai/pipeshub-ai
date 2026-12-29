'use client';

import React, { useState } from 'react';
import { Flex } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';

export interface BulkAction {
  /** Unique key for this action */
  key: string;
  /** Display label */
  label: string;
  /** Material icon name */
  icon: string;
  /** Visual variant — 'danger' renders red/destructive styling */
  variant?: 'default' | 'danger';
  /** Whether this action is disabled */
  disabled?: boolean;
  /** Async handler called when button is clicked */
  onClick: () => void | Promise<void>;
}

export interface EntityBulkActionBarProps {
  /** Number of selected items */
  selectedCount: number;
  /** The noun for the items (e.g. "Users", "Groups") */
  itemLabel?: string;
  /** Actions to display as buttons on the right side */
  actions: BulkAction[];
  /** Whether to show the bar (typically selectedCount > 0) */
  visible: boolean;
}

/** Floats over the foot of a table while rows are ticked: how many, and what can be done with them. */
export function EntityBulkActionBar({
  selectedCount,
  itemLabel = 'Users',
  actions,
  visible,
}: EntityBulkActionBarProps) {
  const { t } = useTranslation();
  const [loadingKey, setLoadingKey] = useState<string | null>(null);

  if (!visible) return null;

  const handleClick = async (action: BulkAction) => {
    if (loadingKey) return; // prevent double-clicks
    setLoadingKey(action.key);
    try {
      await action.onClick();
    } finally {
      setLoadingKey(null);
    }
  };

  return (
    <Flex justify="center" className="selection-tray-dock">
      <Flex align="center" wrap="wrap" className="selection-tray">
        <span className="selection-tray-count">
          {t('workspace.bulk.selected', { count: selectedCount, label: itemLabel })}
        </span>
        <span aria-hidden="true" className="selection-tray-divider" />
        {actions.map((action) => (
          <Button
            key={action.key}
            size="sm"
            intent={action.variant === 'danger' ? 'dangerGhost' : 'quiet'}
            icon={action.icon}
            loading={loadingKey === action.key}
            disabled={action.disabled || loadingKey !== null}
            onClick={() => handleClick(action)}
          >
            {action.label}
          </Button>
        ))}
      </Flex>
    </Flex>
  );
}
