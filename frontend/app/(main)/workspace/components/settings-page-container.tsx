'use client';

import React from 'react';
import { Box } from '@radix-ui/themes';
import { useIsBelowDesktop } from '@/lib/hooks/use-is-mobile';
import { PAGE_INSET } from '@/app/components/ui/responsive';

/** Top padding below 1024px, under the shell's 40px Open sidebar row: the title starts 56px down. */
export const MOBILE_PAGE_PADDING_TOP = 'var(--space-4)';

/** Top padding of every settings page on desktop (--space-7), list and detail alike. */
export const PAGE_PADDING_TOP = 32;

/**
 * A settings page's top padding: `desktop` from 1024px up, MOBILE_PAGE_PADDING_TOP below, where the
 * Open sidebar row already sits above the page. Keyed on the drawer layout, not the phone width, so a
 * tablet title does not drop by the row's height.
 */
export function usePagePaddingTop(desktop: React.CSSProperties['paddingTop']): React.CSSProperties['paddingTop'] {
  return useIsBelowDesktop() ? MOBILE_PAGE_PADDING_TOP : desktop;
}

export interface SettingsPageContainerProps {
  children: React.ReactNode;
}

export function SettingsPageContainer({ children }: SettingsPageContainerProps) {
  const paddingTop = usePagePaddingTop(PAGE_PADDING_TOP);
  return (
    <Box
      style={{
        width: '100%',
        paddingInline: PAGE_INSET,
        paddingTop,
        paddingBottom: 64,
      }}
    >
      {children}
    </Box>
  );
}
