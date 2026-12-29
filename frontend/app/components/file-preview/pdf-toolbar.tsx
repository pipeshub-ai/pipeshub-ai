'use client';

import type React from 'react';
import { useTranslation } from 'react-i18next';
import { IconButton } from '@/app/components/ui/icon-button';
import { PDF_ZOOM_MAX, PDF_ZOOM_MIN } from './types';
import { PreviewPageControls, PreviewToolbar, PreviewToolbarDivider, PreviewZoomControls } from './preview-toolbar';
import type { usePdfZoom } from './use-pdf-zoom';

interface PdfToolbarProps {
  zoom: ReturnType<typeof usePdfZoom>;
  currentPage: number;
  totalPages: number | null;
  onPrevPage: () => void;
  onNextPage: () => void;
  style?: React.CSSProperties;
}

/** Zoom, zoom lock and pages of a paged file, the same in the docked, fullscreen and phone previews. */
export function PdfToolbar({ zoom, currentPage, totalPages, onPrevPage, onNextPage, style }: PdfToolbarProps) {
  const { t } = useTranslation();
  return (
    <PreviewToolbar style={style}>
      <PreviewZoomControls
        scale={zoom.pdfScale}
        min={PDF_ZOOM_MIN}
        max={PDF_ZOOM_MAX}
        onZoomIn={zoom.handlePdfZoomIn}
        onZoomOut={zoom.handlePdfZoomOut}
      />
      <IconButton
        icon={zoom.isZoomLocked ? 'lock' : 'lock_open'}
        active={zoom.isZoomLocked}
        onClick={zoom.toggleZoomLock}
        aria-label={zoom.isZoomLocked ? t('filePreview.unlockZoom') : t('filePreview.lockZoom')}
        tooltip
      />
      <PreviewToolbarDivider />
      <PreviewPageControls currentPage={currentPage} totalPages={totalPages} onPrev={onPrevPage} onNext={onNextPage} />
    </PreviewToolbar>
  );
}
