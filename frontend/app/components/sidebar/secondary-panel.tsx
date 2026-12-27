'use client';

import { Flex, Box } from '@radix-ui/themes';
import { useIsBelowDesktop } from '@/lib/hooks/use-is-mobile';
import {
  SIDEBAR_WIDTH,
  HEADER_HEIGHT,
  CONTENT_PADDING,
} from './constants';
import type { SecondaryPanelProps } from './types';

/**
 * SecondaryPanel — a secondary sidebar panel that opens to the right
 * of the primary sidebar. Used for overflow lists ("More Chats", etc.).
 *
 * Has the same width as the primary sidebar, its own header slot, and
 * a scrollable content area. No footer slot — secondary panels are
 * for browsing/searching, not persistent UI.
 *
 * On mobile, renders full-width to fill the parent full-screen container
 * provided by SidebarBase. Background matches the primary mobile sidebar.
 *
 * Reusable across Chat, KB, and other sidebars.
 */
export function SecondaryPanel({ header, children }: SecondaryPanelProps) {
  // Inside the navigation drawer the panel fills the drawer.
  const isMobile = useIsBelowDesktop();

  return (
    <Flex
      direction="column"
      style={{
        width: isMobile ? '100%' : `${SIDEBAR_WIDTH}px`,
        height: '100%',
        // Frosted, floating over the page (desktop); solid on mobile where it fills the screen
        backgroundColor: isMobile ? 'var(--olive-1)' : 'var(--frost-bg-strong)',
        ...(isMobile
          ? {}
          : {
              backdropFilter: 'var(--frost-filter)',
              WebkitBackdropFilter: 'var(--frost-filter)',
              borderRight: '1px solid var(--gray-a4)',
              boxShadow: '8px 0 32px -8px rgba(0, 0, 0, 0.32)',
            }),
        flexShrink: 0,
        fontFamily: 'Manrope, sans-serif',
      }}
    >
      {/* Header — fixed height */}
      <Box
        className={isMobile ? undefined : 'secondary-panel-header'}
        style={{
          height: `${HEADER_HEIGHT}px`,
          flexShrink: 0,
        }}
      >
        {header}
      </Box>

      {/* Scrollable content area */}
      <Box
        className="no-scrollbar"
        style={{
          flex: 1,
          overflowY: 'auto',
          padding: CONTENT_PADDING,
        }}
      >
        {children}
      </Box>
    </Flex>
  );
}
