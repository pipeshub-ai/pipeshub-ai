'use client';

import type React from 'react';
import { Flex, Separator, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { IconButton } from '@/app/components/ui/icon-button';

/** The bar that floats over the bottom of a preview: zoom, pages, and what a page adds of its own. */
export function PreviewToolbar({ children, style }: { children: React.ReactNode; style?: React.CSSProperties }) {
  return (
    <Flex
      align="center"
      justify="center"
      gap="1"
      wrap="wrap"
      style={{
        position: 'absolute',
        bottom: 'var(--space-4)',
        left: '50%',
        transform: 'translateX(-50%)',
        maxWidth: 'calc(100% - var(--space-4))',
        width: 'max-content',
        padding: 'var(--space-1)',
        background: 'var(--color-panel-solid)',
        border: '1px solid var(--border-default)',
        borderRadius: 'var(--radius-3)',
        boxShadow: 'var(--shadow-4)',
        // Above .PdfHighlighter__highlight-layer (z-3) / tips (z-6); avoid PDF text/hit target stealing clicks
        zIndex: 'var(--z-float)',
        isolation: 'isolate',
        ...style,
      }}
    >
      {children}
    </Flex>
  );
}

export function PreviewToolbarDivider() {
  return <Separator orientation="vertical" style={{ height: 16, margin: '0 var(--space-1)' }} />;
}

/** The figure between two buttons; its width holds, so the buttons stay put while it changes. */
function ToolbarValue({ children }: { children: React.ReactNode }) {
  return (
    <Text
      size="2"
      weight="medium"
      align="center"
      style={{ minWidth: 48, color: 'var(--text-primary)', fontVariantNumeric: 'tabular-nums' }}
    >
      {children}
    </Text>
  );
}

interface PreviewZoomControlsProps {
  scale: number;
  min: number;
  max: number;
  onZoomIn: () => void;
  onZoomOut: () => void;
}

export function PreviewZoomControls({ scale, min, max, onZoomIn, onZoomOut }: PreviewZoomControlsProps) {
  const { t } = useTranslation();
  return (
    <>
      <IconButton icon="remove" onClick={onZoomOut} disabled={scale <= min} aria-label={t('chat.zoomOut')} tooltip />
      <ToolbarValue>{Math.round(scale * 100)}%</ToolbarValue>
      <IconButton icon="add" onClick={onZoomIn} disabled={scale >= max} aria-label={t('chat.zoomIn')} tooltip />
    </>
  );
}

interface PreviewPageControlsProps {
  currentPage: number;
  /** null until the file has said how many it has. */
  totalPages: number | null;
  onPrev: () => void;
  onNext: () => void;
}

export function PreviewPageControls({ currentPage, totalPages, onPrev, onNext }: PreviewPageControlsProps) {
  const { t } = useTranslation();
  return (
    <>
      <IconButton
        icon="chevron_left"
        aria-label={t('common.previousPage')}
        tooltip
        onClick={onPrev}
        disabled={currentPage === 1}
      />
      <ToolbarValue>
        {currentPage}/{totalPages ?? '?'}
      </ToolbarValue>
      <IconButton
        icon="chevron_right"
        aria-label={t('common.nextPage')}
        tooltip
        onClick={onNext}
        disabled={totalPages === null || currentPage === totalPages}
      />
    </>
  );
}
