'use client';

import React, { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Dialog, Flex, Text, VisuallyHidden } from '@radix-ui/themes';
import { IconButton } from '@/app/components/ui/icon-button';

interface TableFullscreenWrapperProps {
  children: React.ReactNode;
  /** Saves the table's rows as a CSV file. Leave out where the rows are not known. */
  onDownloadCsv?: () => void;
}

/**
 * Wraps any table (markdown GFM or CSV) with an expand button and a fullscreen dialog.
 *
 * Button placement: a tiny ghost icon sits in a dedicated 24 px toolbar row ABOVE
 * the table border. This avoids every absolute-positioning edge case (overflow
 * clipping, z-index conflicts with sticky headers, wrapper-vs-table width mismatch).
 *
 * Fullscreen horizontal scroll: the dialog uses a SINGLE outer scroll container
 * (`overflow: auto` on the flex-fill Box).  Inside it a `min-width:100% / width:max-content`
 * div forces the wide table to overflow that outer Box rather than the inner table Box,
 * so the horizontal scrollbar is always pinned at the visible bottom of the dialog.
 *
 * CSS variables used (set on the outer scroll Box so they cascade to all cells):
 *   --table-cell-max-width   : none   (removes the 280 px per-column cap)
 *   --table-wrapper-max-height : none (removes the 55 vh row cap)
 */
export function TableFullscreenWrapper({ children, onDownloadCsv }: TableFullscreenWrapperProps) {
  const [open, setOpen] = useState(false);
  const { t } = useTranslation();

  return (
    <Box style={{ marginBottom: 'var(--space-3)' }}>
      {/* ── Expand toolbar ── */}
      <Flex
        className="touch-row"
        justify="end"
        align="center"
        style={{ marginBottom: '2px' }}
      >
        <IconButton
          icon="open_in_full"
          tooltip
          aria-label={t('chat.expandTable')}
          onClick={() => setOpen(true)}
        />
        {onDownloadCsv && (
          <IconButton
            icon="download"
            tooltip
            aria-label={t('chat.downloadCsv')}
            style={{ marginLeft: 'var(--space-1)' }}
            onClick={onDownloadCsv}
          />
        )}
      </Flex>

      {/* ── Constrained table ── */}
      {children}

      {/* ── Fullscreen dialog ── */}
      <Dialog.Root open={open} onOpenChange={setOpen}>
        <Dialog.Content
          className="app-dialog"
          // The panel itself: focus on the first tool would open its tooltip.
          onOpenAutoFocus={(event) => { event.preventDefault(); (event.currentTarget as HTMLElement).focus(); }}
          // No fixed height: a short table gets a short dialog; the scroller below takes over at the max.
          style={{ maxWidth: '92vw', width: '92vw', maxHeight: '88vh', backgroundColor: 'var(--color-panel-solid)' }}
        >
          <VisuallyHidden>
            <Dialog.Title>{t('chat.fullTableView')}</Dialog.Title>
          </VisuallyHidden>

          {/* Header bar */}
          <Flex
            align="center"
            justify="between"
            style={{
              padding: 'var(--space-3) var(--space-4)',
              borderBottom: '1px solid var(--border-subtle)',
              flexShrink: 0,
            }}
          >
            <Text size="2" weight="medium" style={{ color: 'var(--text-secondary)' }}>
              {t('chat.fullTableView')}
            </Text>
            <Flex className="touch-row" align="center" gap="1">
              {onDownloadCsv && (
                <IconButton
                  icon="download"
                  tooltip
                  aria-label={t('chat.downloadCsv')}
                  onClick={onDownloadCsv}
                 />
              )}
              <Dialog.Close>
                <IconButton
                  icon="close"
                  aria-label={t('common.close')}
                 />
              </Dialog.Close>
            </Flex>
          </Flex>

          {/*
           * Single outer scroll container — handles BOTH vertical and horizontal
           * scrolling for the entire table.
           *
           * The inner `div` uses `min-width: 100%; width: max-content` so that when
           * the table is wider than the dialog, the overflow is reported to THIS Box
           * (not to the inner table Box), placing the horizontal scrollbar at the
           * fixed bottom of this visible area — always accessible without scrolling
           * to the end of the table rows.
           *
           * CSS vars cascade to every <th> / <td> / table-Box in `children`,
           * removing the normal-view width and height caps.
           */}
          <Box
            data-table-scroll-area
            style={{
              flex: 1,
              minHeight: 0,
              overflow: 'auto',
              padding: 'var(--space-3)',
              '--table-cell-max-width': 'min(35vw, 480px)',
              '--table-wrapper-max-height': 'none',
            } as React.CSSProperties}
          >
            <div style={{ minWidth: '100%', width: 'max-content' }}>
              {children}
            </div>
          </Box>
        </Dialog.Content>
      </Dialog.Root>
    </Box>
  );
}
