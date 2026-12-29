'use client';

import React from 'react';
import { Flex } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';

export type SidebarLoadMoreButtonProps = {
  onClick: () => void;
  disabled?: boolean;
  loading?: boolean;
  /** Merged into outer `Flex` (padding, marginBottom, etc.) */
  flexStyle?: React.CSSProperties;
  /** Override idle label (default: `agentBuilder.loadMore`) */
  idleLabel?: string;
  /** Override loading label (default: `agentBuilder.loadingMore`) */
  loadingLabel?: string;
};

/**
 * Shared “Load more” control for the KB / All Records sidebars.
 */
export function SidebarLoadMoreButton({
  onClick,
  disabled = false,
  loading = false,
  flexStyle,
  idleLabel,
  loadingLabel,
}: SidebarLoadMoreButtonProps) {
  const { t } = useTranslation();
  const idle = idleLabel ?? t('agentBuilder.loadMore');
  const busy = loadingLabel ?? t('agentBuilder.loadingMore');

  return (
    <Flex
      align="center"
      style={{
        width: '100%',
        minWidth: 0,
        boxSizing: 'border-box',
        ...flexStyle,
      }}
    >
      <Button intent="quiet" size="sm" type="button" onClick={onClick} disabled={disabled} loading={loading} loadingLabel={busy}>
        {idle}
      </Button>
    </Flex>
  );
}
