'use client';

import React from 'react';
import { Box, Text, Tooltip } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { useCanHover } from '@/lib/hooks/use-can-hover';
import { SearchField } from '@/app/components/ui/search-field';
import { SettingsPageHeader } from './settings-page-header';
import { PAGE_PADDING_TOP, usePagePaddingTop } from './settings-page-container';

export interface EntityPageHeaderProps {
  /** Page title (e.g. "Users") */
  title: string;
  /** Shown beside the title, e.g. a Beta badge */
  badge?: React.ReactNode;
  /** Page subtitle */
  subtitle: string;
  /** Search input placeholder */
  searchPlaceholder?: string;
  /** Current search value; the search field shows only with `onSearchChange` */
  searchValue?: string;
  /** Callback when search input changes */
  onSearchChange?: (value: string) => void;
  /** CTA button label; the button shows only with `onCtaClick` */
  ctaLabel?: string;
  /** CTA button Material icon name */
  ctaIcon?: string;
  /** Callback when CTA is clicked */
  onCtaClick?: () => void;
  /** Optional extra actions rendered to the left of the primary CTA button */
  additionalActions?: React.ReactNode;
  /** When true, the CTA button is disabled (e.g. a prerequisite isn't met) */
  ctaDisabled?: boolean;
  /** Tooltip shown on hover — most useful to explain why the CTA is disabled */
  ctaTooltip?: string;
  /** Space above the title (default 32px; below 1024px the shared narrow padding). Pass a smaller value when a back link already sits above the header. */
  paddingTop?: React.CSSProperties['paddingTop'];
}

/** The page head of a table page (users, groups, teams): `SettingsPageHeader` with a search box, extra actions and the primary button. */
export function EntityPageHeader({
  title,
  badge,
  subtitle,
  searchPlaceholder = 'Search...',
  searchValue,
  onSearchChange,
  ctaLabel,
  ctaIcon,
  onCtaClick,
  additionalActions,
  ctaDisabled = false,
  ctaTooltip,
  paddingTop,
}: EntityPageHeaderProps) {
  const pagePaddingTop = usePagePaddingTop(PAGE_PADDING_TOP);
  const canHover = useCanHover();
  const ctaButton = onCtaClick === undefined ? null : (
    <Button onClick={onCtaClick} disabled={ctaDisabled} icon={ctaIcon}>
      {ctaLabel}
    </Button>
  );

  return (
    <Box style={{ paddingTop: paddingTop ?? pagePaddingTop }}>
      <SettingsPageHeader
        title={title}
        badge={badge}
        subtitle={subtitle}
        actions={
          (onSearchChange || additionalActions || ctaButton) && (
            <>
              {onSearchChange && (
                <Box width={{ initial: '100%', sm: '224px' }}>
                  <SearchField placeholder={searchPlaceholder} value={searchValue ?? ''} onChange={onSearchChange} />
                </Box>
              )}
              {additionalActions}
              {ctaButton && ctaTooltip ? (
                <Tooltip content={ctaTooltip}>
                  <span style={{ display: 'inline-flex' }}>{ctaButton}</span>
                </Tooltip>
              ) : (
                ctaButton
              )}
              {ctaTooltip && !canHover && (
                <Text size="1" style={{ color: 'var(--text-secondary)', width: '100%' }}>
                  {ctaTooltip}
                </Text>
              )}
            </>
          )
        }
      />
    </Box>
  );
}
