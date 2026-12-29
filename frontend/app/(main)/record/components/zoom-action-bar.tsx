'use client';

import { useTranslation } from 'react-i18next';
import { PreviewToolbarDivider, PreviewZoomControls } from '@/app/components/file-preview/preview-toolbar';
import { IconButton } from '@/app/components/ui/icon-button';

interface ZoomActionBarProps {
  zoomLevel: number;
  onZoomIn: () => void;
  onZoomOut: () => void;
  onFitScreen: () => void;
  minZoom: number;
  maxZoom: number;
}

/** The zoom part of the record page's toolbar. */
export function ZoomActionBar({ zoomLevel, onZoomIn, onZoomOut, onFitScreen, minZoom, maxZoom }: ZoomActionBarProps) {
  const { t } = useTranslation();
  return (
    <>
      <PreviewZoomControls scale={zoomLevel} min={minZoom} max={maxZoom} onZoomIn={onZoomIn} onZoomOut={onZoomOut} />
      <IconButton icon="fit_screen" onClick={onFitScreen} aria-label={t('filePreview.fitToScreen')} tooltip />
      <PreviewToolbarDivider />
    </>
  );
}
