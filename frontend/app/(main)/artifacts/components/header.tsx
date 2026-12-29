'use client';

import { Flex } from '@radix-ui/themes';
import { IconButton } from '@/app/components/ui/icon-button';
import { Button } from '@/app/components/ui/button';
import { BetaBadge } from '@/app/components/ui/beta-badge';
import { useIsMobile, useIsBelowDesktop } from '@/lib/hooks/use-is-mobile';
import { SidebarExpandButton } from '@/app/components/sidebar/sidebar-expand-button';
import { ViewToggle } from '@/app/components/data-display/view-toggle';
import { useTranslation } from 'react-i18next';
import type { ArtifactsViewMode } from '../types';

interface ArtifactsHeaderProps {
  onFind: () => void;
  onRefresh: () => void;
  isSearchActive?: boolean;
  viewMode: ArtifactsViewMode;
  onViewModeChange: (mode: ArtifactsViewMode) => void;
}

export function ArtifactsHeader({
  onFind,
  onRefresh,
  isSearchActive,
  viewMode,
  onViewModeChange,
}: ArtifactsHeaderProps) {
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  const isDrawerLayout = useIsBelowDesktop();

  return (
    <Flex
      align="center"
      justify="between"
      gap="3"
      style={{
        height: 40,
        padding: isDrawerLayout ? '0 var(--space-2) 0 var(--space-3)' : '0 var(--space-3)',
        borderBottom: '1px solid var(--border-subtle)',
        flexShrink: 0,
      }}
    >
      <Flex align="center" gap="2" style={{ minWidth: 0 }}>
        {/* Restores a collapsed nav sidebar in place of the app-shell fallback over the title */}
        <SidebarExpandButton placement="inline" />
        <h1
          style={{
            margin: 0,
            fontSize: 'var(--font-size-2)',
            fontWeight: 'var(--font-weight-medium)',
            lineHeight: 'var(--line-height-2)',
            whiteSpace: 'nowrap',
            color: 'var(--text-primary)',
          }}
        >
          {t('nav.allArtifacts')}
        </h1>
        <BetaBadge />
      </Flex>
      <Flex align="center" gap="2">
        {isMobile ? (
          <IconButton size="md" icon="search" active={isSearchActive} onClick={onFind} aria-label={t('action.find')} />
        ) : (
          <Button intent="quiet" size="sm" icon="search" active={isSearchActive} onClick={onFind}>
            {t('action.find')}
          </Button>
        )}
        {isMobile ? (
          <IconButton size="md" icon="refresh" onClick={onRefresh} aria-label={t('action.refresh')} />
        ) : (
          <Button intent="quiet" size="sm" icon="refresh" onClick={onRefresh}>
            {t('action.refresh')}
          </Button>
        )}
        <ViewToggle value={viewMode} onChange={onViewModeChange} />
      </Flex>
    </Flex>
  );
}
